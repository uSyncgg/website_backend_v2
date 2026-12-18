from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.brackets import (
    BracketEvents,
)
from app.models.host_data import Events
from app.services.event_identity import lock_events
from app.services.naming import account_profile_ids

# The lookups every bracket service needs. This module only reads; it imports no other bracket
# service, so they can all import it. Who may do what to an event, who can't play in it and whose
# entrant the event page shows, is in event_permissions. The profile shown as the host gives nobody
# access, but the host's money still goes to and from its account (event_money.host_account).

my_profile_ids = account_profile_ids


async def event_by_public_id(
    public_id: str, db: AsyncSession, lock: bool = False, allow_cancelled: bool = False
) -> BracketEvents:
    """
    The event, row-locked when lock = True. Every change to an event locks it first, so a locked
    read of a cancelled or paid-out event is refused here (409): both are read-only. Cancelling
    itself passes allow_cancelled so a repeat is a no-op (a paid-out event is refused even then).
    """

    query = select(BracketEvents).where(BracketEvents.public_id == public_id)
    event = next(iter(await lock_events(query, db)), None) if lock else await db.scalar(query)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found.")
    if lock and is_cancelled(event) and not allow_cancelled:
        raise HTTPException(status_code=409, detail="This event was cancelled.")
    if lock and event.paid_out_at is not None:
        raise HTTPException(
            status_code=409, detail="This event has paid out its prizes, so it can't be changed."
        )
    return event


def is_listed_lan_bracket(event: BracketEvents) -> bool:
    """
    Whether the event only holds the bracket uSync staff build for a listed LAN's main event
    (spec #148, temporary until listed and hosted events merge). Every special case for such
    brackets goes through this or listed_lan_bracket_clause, so removing them is one grep.
    """

    return event.event.hosting == "listed"


def listed_lan_bracket_clause() -> ColumnElement[bool]:
    """is_listed_lan_bracket as a SQL condition on bracket_events, for queries."""

    return BracketEvents.event.has(Events.hosting == "listed")


def is_cancelled(event: BracketEvents) -> bool:
    """
    Whether the event's bracket is cancelled. A listed LAN can also be cancelled on its own, with no
    cancel_reason, and then its bracket still runs.
    """

    return event.event.cancel_reason is not None


def cancelled_clause() -> ColumnElement[bool]:
    """is_cancelled as a SQL condition, for queries that join Events."""

    return Events.cancel_reason.is_not(None)


def cancelled_at(event: BracketEvents) -> datetime | None:
    """When the bracket was cancelled, or None if it isn't."""

    return event.event.cancelled_at if is_cancelled(event) else None
