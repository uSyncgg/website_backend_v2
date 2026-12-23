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

    account = await db.scalar(
        # Leaves rows that point at the account free to be added meanwhile.
        select(UsersParent.id).where(UsersParent.id == account_id).with_for_update(key_share=True)
    )
    # Someone can log in before finishing their Account Sign-up.
    if account is None:
        raise NotFound("Profile not completed.")
