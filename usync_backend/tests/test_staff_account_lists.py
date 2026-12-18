import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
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


@dataclass
class ProfileCases:
    staff: Account
    one_profile: Account
    two_profiles: Account
    default: Profiles


async def create_profile_cases() -> ProfileCases:
    """Staff, an account with one profile, and one whose newer second profile is its default."""

    staff, one_profile, two_profiles = (
        await create_staff(),
        await create_account(),
        await create_account(),
    )
    default = await add_default_profile(two_profiles)
    return ProfileCases(staff, one_profile, two_profiles, default)


def assert_names_come_with_their_profiles(
    shown: dict[str, tuple[str | None, str | None]], cases: ProfileCases
) -> None:
    assert shown[str(cases.one_profile.id)] == (
        cases.one_profile.username,
        cases.one_profile.profile_public_id,
    )
    assert shown[str(cases.two_profiles.id)] == (cases.default.username, cases.default.public_id)


async def test_staff_see_which_profile_each_accounts_username_comes_from(
    client: httpx.AsyncClient, signed_up: list[SignUp]
):
    cases = await create_profile_cases()
    unfinished = uuid.uuid4()
    for account in (cases.staff, cases.one_profile, cases.two_profiles):
        await sign_up(signed_up, account.id, account.email)
    await sign_up(signed_up, unfinished, f"{unfinished.hex[:12]}@example.com")

    response = await client.get("/admin/accounts", headers=cases.staff.headers)

    assert response.status_code == 200, response.text
    shown = {row["id"]: (row["username"], row["public_id"]) for row in response.json()["accounts"]}
    assert_names_come_with_their_profiles(shown, cases)
    assert shown[str(unfinished)] == (None, None)


async def test_money_staff_see_which_profile_each_wallets_username_comes_from(
    client: httpx.AsyncClient,
):
    cases = await create_profile_cases()
    profile_gone = await create_account()
    async with AsyncSessionLocal.begin() as db:
        await db.execute(delete(Profiles).where(Profiles.id == profile_gone.profile_id))

    response = await client.get("/admin/wallets/summary", headers=cases.staff.headers)

    assert response.status_code == 200, response.text
    shown = {
        row["accountId"]: (row["username"], row["publicId"]) for row in response.json()["items"]
    }
    assert_names_come_with_their_profiles(shown, cases)
    assert shown[str(profile_gone.id)] == (None, None)
