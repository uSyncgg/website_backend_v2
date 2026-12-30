import uuid
from dataclasses import dataclass

import httpx

from app.core.db import AsyncSessionLocal
from app.models.admin import Admins
from app.models.users import Profiles, ProfileType, UsersParent
from tests.support.fake_supabase import FakeSupabase
from tests.support.login import login_token
from tests.support.outside_services import OutsideServices


@dataclass(frozen=True)
class Account:
    id: uuid.UUID
    email: str
    profile_id: uuid.UUID
    profile_public_id: str
    username: str

    @property
    def headers(self) -> dict[str, str]:
        """Pass these with a request to make it as this account."""
        return {"Authorization": f"Bearer {login_token(self.id, self.email)}"}


async def create_account(profile_type: ProfileType = "player") -> Account:
    """An account with one profile, so it has an empty wallet too."""

    unique = uuid.uuid4().hex[:12]
    account = Account(
        id=uuid.uuid4(),
        email=f"{unique}@example.com",
        profile_id=uuid.uuid4(),
        profile_public_id=unique,
        username=f"{profile_type}-{unique}",
    )
    async with AsyncSessionLocal.begin() as db:
        db.add(UsersParent(id=account.id, email=account.email))
        await db.flush()
        db.add(
            Profiles(
                id=account.profile_id,
                public_id=account.profile_public_id,
                account_id=account.id,
                type=profile_type,
                username=account.username,
                canonical_username=account.username,
            )
        )
    return account


async def create_staff(*, can_manage_money: bool = True) -> Account:
    staff = await create_account()
    await make_staff(staff, can_manage_money=can_manage_money)
    return staff


async def make_staff(account: Account, *, can_manage_money: bool = True) -> None:
    """Puts an account that's already playing, or running events, on uSync staff."""

    async with AsyncSessionLocal.begin() as db:
        db.add(Admins(user_id=account.id, can_manage_money=can_manage_money))


async def add_player_profile(account: Account) -> Account:
    """A second profile, as an account's only one can't be deleted. See add_profile."""

    return await add_profile(account, "player")


async def add_profile(account: Account, profile_type: ProfileType) -> Account:
    """
    Another profile for the account, which has none of that type yet. Returns the account as that
    profile: same id and email, the new profile's id, public id and username.
    """

    unique = uuid.uuid4().hex[:12]
    profile = Account(
        id=account.id,
        email=account.email,
        profile_id=uuid.uuid4(),
        profile_public_id=unique,
        username=unique,
    )
    async with AsyncSessionLocal.begin() as db:
        db.add(
            Profiles(
                id=profile.profile_id,
                public_id=unique,
                account_id=account.id,
                type=profile_type,
                username=unique,
                canonical_username=unique,
            )
        )
    return profile


async def turn_off_bracket_hosting(account: Account) -> None:
    """So the account's profile can't host events on uSync, as uSync staff do."""

    async with AsyncSessionLocal.begin() as db:
        (await db.get_one(Profiles, account.profile_id)).bracket_hosting = False


async def set_verified(account: Account, verified: bool = True) -> None:
    """The account gains or loses verification, which uSync sets by hand."""

    async with AsyncSessionLocal.begin() as db:
        (await db.get_one(UsersParent, account.id)).verified = verified


async def delete_own_account(
    client: httpx.AsyncClient, outside_services: OutsideServices, account: Account
) -> None:
    """The account deletes itself. A fake Supabase accepts deleting its login and files."""

    outside_services.allow("supabase.invalid", FakeSupabase())
    deleted = await client.delete("/users/me", headers=account.headers)
    assert deleted.status_code == 204, deleted.text
