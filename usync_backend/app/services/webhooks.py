import logging
from datetime import UTC, datetime
from typing import Literal, TypedDict

from fastapi import HTTPException
from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.pass_orders import PassOrders
from app.services import event_lifecycle as lifecycle
from app.services import wallet
from app.services.money_alerts import format_money, send_money_alert
from app.services.pass_holds import (
    RELEASED_UNPAID_STATUSES,
    SLOT_HOLDING_STATUSES,
    UNPAID_HOLD_STATUSES,
    release_pass_order,
)
from app.services.pass_orders import check_and_send, get_pass_event_helper, host_confirmation
from app.services.stripe_events import read_stripe_event

logger = logging.getLogger(__name__)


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

    # Not one of ours. Looking it up anyway would match pass orders that have no PaymentIntent.
    if not payment_intent_id:
        return {"status": "ignored"}

    # Wallet deposits are their own PaymentIntents; everything else here is a LAN pass.
    deposit = await wallet.deposit_for_payment_intent(payment_intent_id, db, lock=True)
    if deposit is not None:
        await wallet.handle_deposit_event(event["type"], deposit, db, stripe_object)
        return {"status": "ok"}

    stmt = select(PassOrders).where(PassOrders.stripe_payment_intent_id == payment_intent_id)
    result = await db.execute(stmt)
    pass_order = result.scalars().first()

    if pass_order is None:
        return {"status": "ignored"}

    event_pass, event_name = await get_pass_event_helper(pass_order, db)

    if event["type"] == "payment_intent.succeeded":
        await _record_payment_result(pass_order, "paid", db)

        if pass_order.payment_status == "paid":
            try:
                await check_and_send(pass_order, db, event_name)
            except Exception:
                logger.exception("Failed to send receipt email for pass order %s", pass_order.id)

            try:
                await host_confirmation(event_pass, event_name, pass_order, db)
            except Exception:
                logger.exception(f"PASS ORDER: {pass_order}")
                logger.exception(f"Failed to send host confirmation email {event_pass.id}")

            # Read after the payment is committed, and a cancel counts paid passes after its own
            # commit, so whichever comes second tells staff.
            if await lifecycle.event_cancelled(pass_order.event_id, db):
                await _ask_staff_to_refund(
                    pass_order, event_name, payment_intent_id, "the event was cancelled"
                )
        elif pass_order.payment_status in RELEASED_UNPAID_STATUSES:
            await _ask_staff_to_refund(
                pass_order,
                event_name,
                payment_intent_id,
                f"the order is {pass_order.payment_status}, so they have no pass",
            )

    elif event["type"] == "payment_intent.payment_failed":
        await _record_payment_result(pass_order, "payment_failed", db)
    elif event["type"] == "payment_intent.canceled":
        # Final: give the slot back. No-op if the sweeper already released it as "expired".
        await release_pass_order(pass_order.id, "canceled", db)
    elif event["type"] == "charge.refunded":
        if stripe_object["refunded"]:
            # Fully refunded: the team is out, give the slot back. Duplicate webhooks are no-ops.
            # Unpaid orders too: the refund's webhook can arrive before the payment's.
            await release_pass_order(
                pass_order.id, "refunded", db, from_statuses=SLOT_HOLDING_STATUSES
            )
        else:
            logger.info("Partial refund on pass order %s; slot kept", pass_order.id)
    elif event["type"] == "charge.dispute.funds_withdrawn":
        # "refunded" because the unique indexes only free a team name for statuses they list.
        await release_pass_order(pass_order.id, "refunded", db, from_statuses=SLOT_HOLDING_STATUSES)
    elif event["type"] == "charge.dispute.funds_reinstated":
        # Not restored automatically: the slot may have been resold.
        await send_money_alert(
            "uSync won a pass chargeback",
            {
                "event": event_name or "unknown",
                "pass order": str(pass_order.id),
                "PaymentIntent": payment_intent_id,
                "what happened": "the money is back with uSync, but the buyer's slot was NOT restored",
            },
        )

    return {"status": "ok"}


async def _record_payment_result(
    pass_order: PassOrders, result: Literal["paid", "payment_failed"], db: AsyncSession
) -> None:
    """
    Asynchronous function to record how a payment went. A paid or refunded pass order stays as it
    is. A released one keeps its status, but a payment on it still records when it was paid, or
    the event would look like it never held money.

    ::param pass_order the pass order the payment is for, reloaded with the status it ends up with
    ::param result how the payment went
    ::param db the Asynchronous database Session
    """

    unpaid = PassOrders.payment_status.in_(UNPAID_HOLD_STATUSES)
    stmt = update(PassOrders).where(PassOrders.id == pass_order.id)
    if result == "paid":
        # One statement, so an order released while this waits for its row is still seen. Stripe
        # can send the payment again, so the first date stays.
        stmt = stmt.where(
            PassOrders.payment_status.in_((*UNPAID_HOLD_STATUSES, *RELEASED_UNPAID_STATUSES))
        ).values(
            payment_status=case((unpaid, "paid"), else_=PassOrders.payment_status),
            paid_at=func.coalesce(PassOrders.paid_at, datetime.now(UTC)),
        )
    else:
        stmt = stmt.where(unpaid).values(payment_status=result)

    await db.execute(stmt)
    await db.commit()
    await db.refresh(pass_order)


async def _ask_staff_to_refund(
    pass_order: PassOrders, event_name: str | None, payment_intent_id: str, problem: str
) -> None:
    """
    Asynchronous function to ask staff to refund a payment that arrived after its pass order was released
    (the slot may have been resold, so the buyer can't have it back) or its event was cancelled.

    ::param pass_order the pass order that was paid for
    ::param event_name the name of the event the pass is for
    ::param payment_intent_id the Stripe PaymentIntent to refund
    ::param problem why the payment has to go back
    """

    logger.error("Pass order %s paid, but %s; staff must refund it", pass_order.id, problem)
    alerted = await send_money_alert(
        "Refund a pass payment in Stripe",
        {
            "event": event_name or "unknown",
            "pass order": str(pass_order.id),
            "buyer": pass_order.contact_email,
            "amount": format_money(pass_order.total_snapshot_cents),
            "PaymentIntent": payment_intent_id,
            "what happened": f"the buyer paid, but {problem}",
            "what to do": "refund the payment in Stripe, unless it already has been",
        },
    )
    if not alerted:
        # Nothing else tells staff the buyer is owed money, so have Stripe send this again.
        raise HTTPException(status_code=500, detail="Failed to alert staff")
