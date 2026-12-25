import uuid

from fastapi import HTTPException
from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.brackets import BracketEvents, Brackets
from app.models.host_data import Events
from app.services.event_identity import lock_events
from app.services.naming import account_profile_ids

# The lookups every bracket service needs. This module only reads; it imports no other bracket
# service, so they can all import it. Who may do what to an event, and who can't play in it, is in
# event_permissions.

my_profile_ids = account_profile_ids


async def event_by_public_id(public_id: str, db: AsyncSession, lock: bool = False) -> BracketEvents:
    """
    The event, row-locked when lock = True. What its stage allows (a cancelled or paid-out event
    is read-only) is event_lifecycle's to say, once the actor is known.
    """

    query = select(BracketEvents).where(BracketEvents.public_id == public_id)
    event = next(iter(await lock_events(query, db)), None) if lock else await db.scalar(query)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found.")
    return event


async def bracket_event_of(event: Events, db: AsyncSession) -> BracketEvents:
    """The hosting details of an event uSync hosts, which every hosted event has."""

    return (await db.scalars(select(BracketEvents).where(BracketEvents.event_id == event.id))).one()


async def bracket_of(event_id: uuid.UUID, db: AsyncSession, lock: bool = False) -> Brackets | None:
    """The event's bracket (row-locked when lock = True), or None before a seeding is saved."""

    query = select(Brackets).where(Brackets.event_id == event_id)
    if lock:
        query = query.with_for_update()
    return (await db.execute(query)).scalars().first()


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
