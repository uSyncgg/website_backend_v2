import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import TypedDict

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.results import affected_rows
from app.models.brackets import NotificationData, Notifications

# Account notifications for the navbar bell. Team invites aren't stored here (they're their own
# table and shown alongside); these are everything else. Types and their `data`:
#
#   team_joined       { team_id, team_name, who }                     someone accepted an invite to your team
#   team_signed_up    { event_id, event_name, team_name }             your entry has its full roster again
#   team_pending      { event_id, event_name, team_name, have, need }  your entry lost a player; pick another (it keeps its spot)
#   entry_dropped     { event_id, event_name, team_name }             the bracket was published while your entry was still short
#   sign_ups_closed   { event_id, event_name, team_name? }            sign-ups closed and seeding started; team_name: your team still needs players
#   event_delayed     { event_id, event_name, starts_at, reason }
#   event_moved       { event_id, event_name, location, starts_at, timezone }   a LAN has a new place; location: only its city and state, as only those who run it see the address, or null if its place is only text; timezone: null if it isn't known. The start can be earlier or later, or the same
#   match_ready       { event_id, event_name, match_id, opponent }    you have a match to play
#   opponent_reported { event_id, event_name, match_id, opponent }    the other side reported a score - confirm yours
#   score_disputed    { event_id, event_name, match_id, opponent }    the two reports disagree; the host decides
#   no_show_reported  { event_id, event_name, match_id, opponent }        you were reported as a no-show
#   issue_opened      { event_id, event_name, issue_type, label, match_id, summary }   host / admins: something's in the queue
#   admin_joined      { event_id, event_name, player }                 your admin invite was accepted
#   team_ownership    { team_id, team_name }                            you now own a team
#   prize_paid        { event_id, event_name, amount_cents, placement }  your prize is in your Earnings
#   host_payout       { event_id, event_name, amount_cents }             host: your share is in your Earnings
#   auto_pay_requested { event_id, event_name, team_name, from, amount_cents }   your captain asks you to turn Auto-Pay on
#   entry_fee_paid    { event_id, event_name, team_name, amount_cents }  your Wallet paid Entry Fees: yours, or your team's
#   entry_refunded    { event_id, event_name, amount_cents }             an Entry Fee you paid is back in your Wallet
#   event_cancelled   { event_id, event_name, reason }                   reason: 'host', 'admin' or 'min_entrants' (too few entered)
#   staff_changed_event { event_id, event_name, summary }            uSync Staff changed your event; summary: the message, which never says who
#   event_deleted     { event_id, event_name }                       uSync Staff deleted it, so there's no page to open
#   wallet_deposit    { amount_cents }                                   your Deposit is in your Wallet
#   wallet_frozen     { amount_cents }                                   a charged back Deposit left your Wallet below zero
#   wallet_adjusted   { amount_cents, reason }                           uSync Staff added money, or took it (negative)
#   deposit_refunded  { amount_cents }                                   your Deposit and its fee went back to your card
#   withdrawal_requested { amount_cents }                                your Withdrawal is waiting for uSync Staff
#   withdrawal_completed { amount_cents }                                uSync Staff sent it
#   withdrawal_returned  { amount_cents, reason }                        uSync Staff didn't send it; it's back in your Earnings
#
# Each user reads only their own rows. The browser gets them live over Supabase Realtime (the
# notifications_select_own RLS policy), and through GET /notifications on load. Reading or
# dismissing one marks it read; read notifications are deleted 90 days later.
#
# Helpers here only add rows to the session; the caller commits with the rest of its change.

NOTIFICATION_LIMIT = 50
RETENTION_DAYS = 90


class NotificationView(TypedDict):
    id: str
    type: str
    data: NotificationData
    read: bool
    created_at: datetime


def notify(
    db: AsyncSession,
    account_ids: Iterable[uuid.UUID | str | None],
    type_: str,
    data: NotificationData,
) -> None:
    for account_id in {str(a) for a in account_ids if a}:
        db.add(Notifications(id=uuid.uuid4(), account_id=account_id, type=type_, data=data))


async def list_notifications(user_id: str, db: AsyncSession) -> list[NotificationView]:
    rows = (
        (
            await db.execute(
                select(Notifications)
                .where(Notifications.account_id == user_id)
                .order_by(Notifications.created_at.desc())
                .limit(NOTIFICATION_LIMIT)
            )
        )
        .scalars()
        .all()
    )

    return [
        {
            "id": str(n.id),
            "type": n.type,
            "data": n.data,
            "read": n.read,
            "created_at": n.created_at,
        }
        for n in rows
    ]


async def mark_read(
    user_id: str, ids: list[uuid.UUID] | None, db: AsyncSession
) -> list[NotificationView]:
    """
    Marks the given notifications (or all of them when `ids` is None) as read.
    """

    query = (
        update(Notifications)
        .where(Notifications.account_id == user_id)
        .where(Notifications.read.is_(False))
        .values(read=True, read_at=clock.now())
    )

    if ids is not None:
        query = query.where(Notifications.id.in_(ids))

    await db.execute(query)
    await db.commit()

    return await list_notifications(user_id, db)


async def delete_old_read(db: AsyncSession) -> int:
    """
    Deletes notifications read more than 90 days ago (the background sweeper; the caller commits).
    """

    cutoff = clock.now() - timedelta(days=RETENTION_DAYS)
    result = await db.execute(
        delete(Notifications)
        .where(Notifications.read.is_(True))
        .where(Notifications.read_at < cutoff)
    )
    return affected_rows(result)
