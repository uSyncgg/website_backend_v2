import logging
from datetime import UTC, datetime

import stripe
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.event_registration import EventRegistrations
from app.services import STRIPE_WEBHOOK_SECRET, wallet
from app.services.event_registration import check_and_send, get_pass_event_helper, host_confirmation
from app.services.registration_holds import RELEASED_STATUSES, release_registration

logger = logging.getLogger(__name__)


async def handle_stripe_webhook(payload: bytes, signature: str, db: AsyncSession) -> dict:
    """
    Asynchronous function to interact with and handle the response of Stripe via webhooks.

    ::param payload the bytes to send to Stripe
    ::param signature the signature to sent to Stripe
    ::param db the Asynchronous database Session

    ::return a dict containing the response from Stripe
    """

    try:
        event = stripe.Webhook.construct_event(payload, signature, STRIPE_WEBHOOK_SECRET)
    except stripe.error.SignatureVerificationError:
        raise HTTPException(status_code=400, detail="Invalid signature")

    # Stripe's objects aren't dicts (no .get()).
    stripe_object = event["data"]["object"].to_dict()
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
        if registration.payment_status in RELEASED_STATUSES:
            # Shouldn't happen: slots are only released after Stripe confirms the cancel.
            logger.error(
                "Registration %s paid after its slot was released; check pass counts",
                registration.id,
            )
        registration.payment_status = "paid"
        registration.paid_at = datetime.now(UTC)
        await db.commit()

        try:
            await check_and_send(registration, db, event_name)
        except Exception:
            logger.exception("Failed to send receipt email for registration %s", registration.id)

        try:
            await host_confirmation(event_pass, event_name, registration, db)
        except Exception:
            logger.exception(f"REGISTRATION: {registration}")
            logger.exception(f"Failed to send host confirmation email {event_pass.id}")

    elif event["type"] == "payment_intent.payment_failed":
        registration.payment_status = "payment_failed"
        await db.commit()
    elif event["type"] == "payment_intent.canceled":
        # Final: give the slot back. No-op if the sweeper already released it as "expired".
        await release_registration(registration.id, "canceled", db)
    elif event["type"] == "charge.refunded":
        if stripe_object["refunded"]:
            # Fully refunded: the team is out, give the slot back. Duplicate webhooks are no-ops.
            await release_registration(registration.id, "refunded", db, from_statuses=("paid",))
        else:
            logger.info("Partial refund on registration %s; slot kept", registration.id)
    elif event["type"] == "charge.dispute.funds_withdrawn":
        # "refunded" because the unique indexes only free a team name for statuses they list.
        await release_registration(registration.id, "refunded", db, from_statuses=("paid",))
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
