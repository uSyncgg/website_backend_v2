import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import Conflict
from app.models.host_data import Events
from app.services.account_lock import lock_account

# How many published events, listed and hosted together, one owner account can have.
# Cancelled ones don't count.
MAX_EVENTS_PER_ACCOUNT = 200


async def check_event_limit(owner_id: uuid.UUID, db: AsyncSession) -> None:
    """
    Refuses another published event once the account is at its limit. Locks the account, so events
    published at the same time can't all pass the count: publish in the same transaction.
    """

    await lock_account(owner_id, db)
    published = (
        await db.execute(
            select(func.count(Events.id))
            .where(Events.user_id == owner_id)
            # League parents, wagers and head-to-heads have no hosting: they aren't events.
            .where(Events.hosting.is_not(None))
            # Not cancelled_clause: a listed LAN can be cancelled with no cancel_reason.
            .where(Events.cancelled_at.is_(None))
        )
    ).scalar_one()
    if published >= MAX_EVENTS_PER_ACCOUNT:
        raise Conflict(f"An account can have up to {MAX_EVENTS_PER_ACCOUNT} published events.")
