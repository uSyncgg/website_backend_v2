import uuid
from typing import Any

from sqlalchemy import select, update

from app.core.db import AsyncSessionLocal
from app.models.brackets import BracketEvents
from app.models.host_data import Events, LanEvents

# Where a hosted event is stored. Until its shared facts are only on `events`, each is kept twice,
# so these check both copies.

SHARED_FACTS = (
    "event_type",
    "name",
    "host_profile_id",
    "game_id",
    "starts_at",
    "team_size",
    "description",
    "cancelled_at",
    "cancel_reason",
)


async def stored_event(public_id: str) -> Events:
    """A hosted event's `events` row, after checking that its bracket says the same."""

    async with AsyncSessionLocal() as db:
        event, bracket = (
            (
                await db.execute(
                    select(Events, BracketEvents)
                    .join(BracketEvents, BracketEvents.event_id == Events.id)
                    .where(BracketEvents.public_id == public_id)
                )
            )
            .tuples()
            .one()
        )
        venue = await db.scalar(select(LanEvents.location).where(LanEvents.event_id == event.id))
        assert facts_of(event) == facts_of(bracket)
        assert venue == (bracket.venue if bracket.event_type == "lan" else None)
    return event


def facts_of(row: Events | BracketEvents) -> dict[str, Any]:
    return {fact: getattr(row, fact) for fact in SHARED_FACTS}


async def stored_lan(event_id: uuid.UUID) -> LanEvents | None:
    async with AsyncSessionLocal() as db:
        return await db.get(LanEvents, event_id)


async def is_stored(event_id: uuid.UUID, public_id: str) -> tuple[bool, bool]:
    """Whether the `events` row and the bracket are still there."""

    async with AsyncSessionLocal() as db:
        bracket = await db.scalar(
            select(BracketEvents.id).where(BracketEvents.public_id == public_id)
        )
        return await db.get(Events, event_id) is not None, bracket is not None


async def spoil_bracket_copies(bracket_id: uuid.UUID, **facts: Any) -> None:
    """
    Changes a bracket's own copies of shared facts without its event, which the app never does.
    Whatever still reads the copies then shows it.
    """

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(BracketEvents).where(BracketEvents.id == bracket_id).values(**facts)
        )
