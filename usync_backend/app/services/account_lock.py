import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFound
from app.models.users import UsersParent


async def lock_account(account_id: uuid.UUID, db: AsyncSession) -> None:
    """
    Makes requests that count what an account already has take turns, until the caller commits.
    Take it before locking the account's drafts or wallet: deleting the account locks its row
    before those, so the other order could deadlock.
    """

    # Someone can log in before finishing their Account Sign-up.
    if await lock_account_if_any(account_id, db) is None:
        raise NotFound("Profile not completed.")


async def lock_account_if_any(account_id: uuid.UUID, db: AsyncSession) -> UsersParent | None:
    """
    lock_account, for an account that may already be gone: deleting it, or one of its profiles.
    Returns the account as it is once locked.
    """

    account: UsersParent | None = await db.scalar(
        select(UsersParent)
        .where(UsersParent.id == account_id)
        # Leaves rows that point at the account free to be added meanwhile, so whoever has one of its
        # events locked can still notify it, instead of deadlocking with this.
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    return account
