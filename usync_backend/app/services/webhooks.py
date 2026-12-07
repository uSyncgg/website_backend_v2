import logging
import uuid
from datetime import UTC, datetime
from typing import Literal, TypedDict

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.event_registration import EventRegistrations
from app.services import wallet
from app.services.event_registration import check_and_send, get_pass_event_helper, host_confirmation
from app.services.registration_holds import (
    UNPAID_HOLD_STATUSES,
    release_registration,
)
from app.services.stripe_events import read_stripe_event

logger = logging.getLogger(__name__)

# Unpaid ones too: the refund's webhook can arrive before the payment's.
REFUNDABLE_STATUSES = (*UNPAID_HOLD_STATUSES, "paid")


class WebhookResult(TypedDict):
    """
    Our reply to Stripe. "ignored" means the event isn't about one of our payments.
    """

    status: Literal["ok", "ignored"]


async def handle_stripe_webhook(
    payload: bytes, signature: str | None, db: AsyncSession
) -> WebhookResult:
    """
    Asynchronous function to interact with and handle the response of Stripe via webhooks.

    ::param payload the request body Stripe sent
    ::param signature the stripe-signature header, or None if it wasn't sent
    ::param db the Asynchronous database Session

    ::return our reply to Stripe
    """

    event = read_stripe_event(payload, signature)
    stripe_object = event["object"]
    # payment_intent.* events carry the PaymentIntent itself; charge.* events (including
    # charge.dispute.*) and refund.* carry a Charge, Dispute or Refund that points at its PaymentIntent.
    payment_intent_id = (
        stripe_object.get("payment_intent")
        if event["type"].startswith(("charge.", "refund."))
        else stripe_object["id"]
    )

    # Not one of ours. Looking it up anyway would match registrations that have no PaymentIntent.
    if not payment_intent_id:
        return {"status": "ignored"}

    # Wallet deposits are their own PaymentIntents; everything else here is a LAN pass.
    deposit = await wallet.deposit_for_payment_intent(payment_intent_id, db, lock=True)
    if deposit is not None:
        await wallet.handle_deposit_event(event["type"], deposit, db, stripe_object)
        return {"status": "ok"}

    stmt = select(EventRegistrations).where(
        EventRegistrations.stripe_payment_intent_id == payment_intent_id
    )
    result = await db.execute(stmt)
    registration = result.scalars().first()

    if registration is None:
        return {"status": "ignored"}

    event_pass, event_name = await get_pass_event_helper(registration, db)

    if event["type"] == "payment_intent.succeeded":
        await _mark_paid(registration, db)

        if registration.payment_status == "paid":
            try:
                await check_and_send(registration, db, event_name)
            except Exception:
                logger.exception(
                    "Failed to send receipt email for registration %s", registration.id
                )

            try:
                await host_confirmation(event_pass, event_name, registration, db)
            except Exception:
                logger.exception(f"REGISTRATION: {registration}")
                logger.exception(f"Failed to send host confirmation email {event_pass.id}")
        elif registration.payment_status in ("expired", "canceled"):
            # Its slot may have been resold, so the buyer can't have it back.
            logger.error(
                "Registration %s paid while %s; staff must refund it",
                registration.id,
                registration.payment_status,
            )
            alerted = await wallet._alert(
                "Refund a pass payment in Stripe",
                {
                    "event": event_name or "unknown",
                    "pass order": str(registration.id),
                    "buyer": registration.contact_email,
                    "amount": wallet._money(registration.total_snapshot_cents),
                    "PaymentIntent": payment_intent_id,
                    "what happened": f"the buyer paid, but the order is {registration.payment_status}, so they have no pass",
                    "what to do": "refund the payment in Stripe, unless it already has been",
                },
            )
            if not alerted:
                # Nothing else tells staff the buyer is owed money, so have Stripe send this again.
                raise HTTPException(status_code=500, detail="Failed to alert staff")

    elif event["type"] == "payment_intent.payment_failed":
        await _mark_payment_failed(registration.id, db)
    elif event["type"] == "payment_intent.canceled":
        # Final: give the slot back. No-op if the sweeper already released it as "expired".
        await release_registration(registration.id, "canceled", db)
    elif event["type"] == "charge.refunded":
        if stripe_object["refunded"]:
            # Fully refunded: the team is out, give the slot back. Duplicate webhooks are no-ops.
            await release_registration(
                registration.id, "refunded", db, from_statuses=REFUNDABLE_STATUSES
            )
        else:
            logger.info("Partial refund on registration %s; slot kept", registration.id)
    elif event["type"] == "charge.dispute.funds_withdrawn":
        # "refunded" because the unique indexes only free a team name for statuses they list.
        await release_registration(
            registration.id, "refunded", db, from_statuses=REFUNDABLE_STATUSES
        )
    elif event["type"] == "charge.dispute.funds_reinstated":
        # Not restored automatically: the slot may have been resold.
        await wallet._alert(
            "uSync won a pass chargeback",
            {
                "event": event_name or "unknown",
                "pass order": str(registration.id),
                "PaymentIntent": payment_intent_id,
                "what happened": "the money is back with uSync, but the buyer's slot was NOT restored",
            },
        )

    return {"status": "ok"}


async def _mark_paid(registration: EventRegistrations, db: AsyncSession) -> None:
    """
    Asynchronous function to record a payment, unless the order is already paid or released.

    ::param registration the registration that was paid for, reloaded with the status it ends up with
    ::param db the Asynchronous database Session
    """

    await db.execute(
        update(EventRegistrations)
        .where(
            EventRegistrations.id == registration.id,
            EventRegistrations.payment_status.in_(UNPAID_HOLD_STATUSES),
        )
        .values(payment_status="paid", paid_at=datetime.now(UTC))
    )
    await db.commit()
    await db.refresh(registration)


async def _mark_payment_failed(registration_id: uuid.UUID, db: AsyncSession) -> None:
    """
    Asynchronous function to record a failed payment, unless the order is already paid or released.

    ::param registration_id the registration whose payment failed
    ::param db the Asynchronous database Session
    """

    await db.execute(
        update(EventRegistrations)
        .where(
            EventRegistrations.id == registration_id,
            EventRegistrations.payment_status.in_(UNPAID_HOLD_STATUSES),
        )
        .values(payment_status="payment_failed")
    )
    await db.commit()
