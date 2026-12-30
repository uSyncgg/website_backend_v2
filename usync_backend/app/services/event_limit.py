import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import Conflict
from app.models.host_data import Events
from app.services import event_lifecycle as lifecycle

# How many published events, listed and hosted together, one owner account can have.
# Cancelled ones don't count.
MAX_EVENTS_PER_ACCOUNT = 200


async def check_event_limit(owner_id: uuid.UUID, db: AsyncSession) -> None:
    """
    Refuses another published event once the account is at its limit. To publish one, lock the
    account first and publish in the same transaction, or events published at the same time could
    all pass the count. Only finding out doesn't need the lock, which publishing holds for as long
    as moderation takes.
    """

    published = (
        await db.execute(
            select(func.count(Events.id))
            .where(Events.user_id == owner_id)
            # League parents, wagers and head-to-heads have no hosting: they aren't events.
            .where(Events.hosting.is_not(None))
            .where(~lifecycle.cancelled_clause())
        )
    ).scalar_one()
    if published >= MAX_EVENTS_PER_ACCOUNT:
        raise Conflict(f"An account can have up to {MAX_EVENTS_PER_ACCOUNT} published events.")
