import uuid
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# Requests that check something no row stands for yet, such as whether a name is free. With no row to
# lock, two at once would both find it free.

# Any numbers no other advisory lock uses (sweeper.LOCK_KEY is one).
_KEYS = {"naming league parents": 321_173, "posting listings": 317_173}


async def take_turn(
    doing: Literal["naming league parents", "posting listings"], db: AsyncSession
) -> None:
    """Waits for others doing the same, and keeps them waiting until the transaction ends."""

    await db.execute(text(f"SELECT pg_advisory_xact_lock({_KEYS[doing]})"))


async def take_turn_on(
    doing: Literal["changing who owns a listing"], row_id: uuid.UUID, db: AsyncSession
) -> None:
    """take_turn, among those doing it to the same row. For when locking the row would be too early."""

    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:doing), hashtext(:row_id))"),
        {"doing": doing, "row_id": str(row_id)},
    )
