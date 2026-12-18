import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import delete, text, update

from app.core.db import AsyncSessionLocal
from app.models.users import Profiles, UsersParent
from tests.support.accounts import Account, create_account, create_staff

# The staff dashboard links each username to the profile it came from, so every row carries
# that profile's public ID.

SignUp = tuple[uuid.UUID, str]


@pytest.fixture
async def signed_up() -> AsyncIterator[list[SignUp]]:
    """
    Gives the accounts to record in auth.users, where the Accounts tab starts from. The test
    wipe leaves auth alone, so they're removed afterwards.
    """

    accounts: list[SignUp] = []
    yield accounts
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            text("DELETE FROM auth.users WHERE id = ANY(:ids)"),
            {"ids": [account_id for account_id, _ in accounts]},
        )


async def sign_up(signed_up: list[SignUp], account_id: uuid.UUID, email: str) -> None:
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            text("INSERT INTO auth.users (id, email, created_at) VALUES (:id, :email, now())"),
            {"id": account_id, "email": email},
        )
    signed_up.append((account_id, email))


async def add_default_profile(account: Account) -> Profiles:
    """A host profile made after the account's first one, and set as its default."""

    unique = uuid.uuid4().hex[:12]
    profile = Profiles(
        id=uuid.uuid4(),
        public_id=unique,
        account_id=account.id,
        type="host",
        username=f"host-{unique}",
        canonical_username=f"host-{unique}",
        created_at=datetime.now(UTC) + timedelta(minutes=1),
    )
    async with AsyncSessionLocal.begin() as db:
        db.add(profile)
        await db.flush()
        await db.execute(
            update(UsersParent)
            .where(UsersParent.id == account.id)
            .values(default_profile_id=profile.id)
        )
    return profile


async def test_staff_see_which_profile_each_accounts_username_comes_from(
    client: httpx.AsyncClient, signed_up: list[SignUp]
):
    staff, one_profile, two_profiles = (
        await create_staff(),
        await create_account(),
        await create_account(),
    )
    default = await add_default_profile(two_profiles)
    unfinished = uuid.uuid4()
    for account in (staff, one_profile, two_profiles):
        await sign_up(signed_up, account.id, account.email)
    await sign_up(signed_up, unfinished, f"{unfinished.hex[:12]}@example.com")

    response = await client.get("/admin/accounts", headers=staff.headers)

    assert response.status_code == 200, response.text
    rows = {row["id"]: row for row in response.json()["accounts"]}
    assert (rows[str(one_profile.id)]["username"], rows[str(one_profile.id)]["public_id"]) == (
        one_profile.username,
        one_profile.profile_public_id,
    )
    assert (rows[str(two_profiles.id)]["username"], rows[str(two_profiles.id)]["public_id"]) == (
        default.username,
        default.public_id,
    )
    assert (rows[str(unfinished)]["username"], rows[str(unfinished)]["public_id"]) == (None, None)


async def test_money_staff_see_which_profile_each_wallets_username_comes_from(
    client: httpx.AsyncClient,
):
    staff, one_profile, two_profiles = (
        await create_staff(),
        await create_account(),
        await create_account(),
    )
    default = await add_default_profile(two_profiles)
    profile_gone = await create_account()
    async with AsyncSessionLocal.begin() as db:
        await db.execute(delete(Profiles).where(Profiles.id == profile_gone.profile_id))

    response = await client.get("/admin/wallets/summary", headers=staff.headers)

    assert response.status_code == 200, response.text
    rows = {row["accountId"]: row for row in response.json()["items"]}
    assert (rows[str(one_profile.id)]["username"], rows[str(one_profile.id)]["publicId"]) == (
        one_profile.username,
        one_profile.profile_public_id,
    )
    assert (rows[str(two_profiles.id)]["username"], rows[str(two_profiles.id)]["publicId"]) == (
        default.username,
        default.public_id,
    )
    assert (rows[str(profile_gone.id)]["username"], rows[str(profile_gone.id)]["publicId"]) == (
        None,
        None,
    )
