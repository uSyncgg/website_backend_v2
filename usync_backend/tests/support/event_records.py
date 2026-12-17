import uuid
from typing import Any

from sqlalchemy import select, text

from app.core.db import AsyncSessionLocal
from app.models.brackets import BracketEvents
from app.models.host_data import Events, LanEvents

# Where an event with a bracket is stored.


async def stored_event(public_id: str) -> Events:
    """The `events` row of an event with a bracket."""

    async with AsyncSessionLocal() as db:
        return (
            await db.scalars(
                select(Events)
                .join(BracketEvents, BracketEvents.event_id == Events.id)
                .where(BracketEvents.public_id == public_id)
            )
        ).one()


async def stored_bracket(public_id: str) -> dict[str, Any]:
    """Every column of the bracket's row, as stored. Raw SQL, so it shows columns the model lacks."""

    async with AsyncSessionLocal() as db:
        row = await db.execute(
            text("SELECT to_jsonb(b) FROM bracket_events b WHERE public_id = :public_id"),
            {"public_id": public_id},
        )
        stored: dict[str, Any] = row.scalar_one()
        return stored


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
