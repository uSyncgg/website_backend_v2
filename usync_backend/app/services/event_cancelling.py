import uuid
from typing import TypedDict

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import AfterCommit, LoginClaims
from app.core.errors import DomainError
from app.models.pass_orders import PassOrders
from app.services import BASE_URL, pass_holds
from app.services import event_money as money
from app.services import event_permissions as permissions
from app.services.admin_audit import log_staff_action
from app.services.claim_outcomes import OutcomeEmail, send_after_commit
from app.services.claim_settling import reject_claims_on_cancelled
from app.services.event_identity import EventAndBracket
from app.services.money_alerts import format_money, send_money_alert

# Cancelling an event, listed or hosted: one cancel covers everything in it, a listed LAN's
# staff-built bracket included, and nothing undoes it. Cancelling it again changes nothing. The Event
# Claims waiting on it are rejected with it.
#
# Entry fees and guarantees are refunded with the cancel (event_money.cancel). Passes wait until it
# has committed: from then on no order can be placed or start its payment, so looking for unpaid and
# paid ones misses none, and a Stripe outage can't stop the cancel. Unpaid orders are released, and
# staff refund the paid ones by hand. A payment that lands later still is the webhook's to report.


class CancelledEvent(TypedDict):
    # The bracket's public id, or the event's own id if it has no bracket.
    id: str
    cancelledAt: str | None


async def cancel_as_owner(
    user_id: str, event_id: str, db: AsyncSession, after_commit: AfterCommit
) -> CancelledEvent:
    """
    The event's owner calls it off.

    ::param event_id the event's own id, or its bracket's public id
    """

    acting = await permissions.whole_event_for_action(user_id, event_id, "cancel_event", db)
    if not acting.no_op:
        await money.cancel(acting.target, "host", db)
        claim_emails = await reject_claims_on_cancelled(acting.target.event.id, db)
        await _commit_and_follow_up(acting.target, claim_emails, db, after_commit)
    return _cancelled(acting.target)


async def can_cancel(actor: permissions.Actor, target: EventAndBracket, db: AsyncSession) -> bool:
    """Whether cancel_as_owner would cancel it now for the account. Not if it's cancelled already."""

    try:
        acting = await permissions.require_on_whole(actor, target, "cancel_event", db, lock=False)
    except DomainError:
        return False
    return not acting.no_op


async def cancel_as_staff(
    staff: LoginClaims, event_id: str, reason: str, db: AsyncSession, after_commit: AfterCommit
) -> CancelledEvent:
    """
    uSync staff cancel any event, finished or not (e.g. a broken one that can't pay out). One that
    held money needs money access. Audit logged with their reason.

    ::param event_id the event's own id, or its bracket's public id
    """

    acting = await permissions.whole_event_for_action(
        staff["sub"], event_id, "cancel_any_event", db
    )
    target = acting.target
    if acting.no_op:
        return _cancelled(target)
    if await money.held_money([target.event.id], db):
        permissions.require(acting.actor, "cancel_event_that_held_money")
    await money.cancel(target, "admin", db)
    log_staff_action(
        db,
        staff,
        "event_cancel",
        {"event_id": target.public_id, "event_name": target.name, "reason": reason},
    )
    claim_emails = await reject_claims_on_cancelled(target.event.id, db)
    await _commit_and_follow_up(target, claim_emails, db, after_commit)
    return _cancelled(target)


def _cancelled(target: EventAndBracket) -> CancelledEvent:
    cancelled_at = target.event.cancelled_at
    return {
        "id": target.public_id,
        "cancelledAt": cancelled_at.isoformat() if cancelled_at else None,
    }


async def _commit_and_follow_up(
    target: EventAndBracket,
    claim_emails: list[OutcomeEmail],
    db: AsyncSession,
    after_commit: AfterCommit,
) -> None:
    await db.commit()
    after_commit.listing_caches.clear()
    send_after_commit(claim_emails, after_commit)
    # After the response, as Stripe is asked about one order at a time.
    after_commit.background_tasks.add_task(
        pass_holds.release_cancelled_event, target.event.id, after_commit.stripe
    )
    await _ask_staff_to_refund_passes(target.event.id, target.name, db)


async def _ask_staff_to_refund_passes(event_id: uuid.UUID, name: str, db: AsyncSession) -> None:
    paid, total_cents = (
        (
            await db.execute(
                select(
                    func.count(), func.coalesce(func.sum(PassOrders.total_snapshot_cents), 0)
                ).where(PassOrders.event_id == event_id, pass_holds.owed_a_refund())
            )
        )
        .tuples()
        .one()
    )
    if not paid:
        return
    await send_money_alert(
        "Refund a cancelled event's passes in Stripe",
        {
            "event": name,
            "paid passes": paid,
            "total": format_money(total_cents),
            "pass page": f"{BASE_URL}/admin/passes/{event_id}",
            "what to do": "refund every paid pass in full in Stripe, platform fee included",
        },
    )
