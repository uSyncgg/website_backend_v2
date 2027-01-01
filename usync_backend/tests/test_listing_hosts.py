import uuid
from collections.abc import Awaitable, Callable

import httpx
import pytest

from app.core.db import AsyncSessionLocal
from app.models.users import Hosts
from tests.support.accounts import Account, add_player_profile, create_account
from tests.support.fake_openai import FakeOpenAI
from tests.support.fake_supabase import FakeSupabase
from tests.support.information_pages import LAN_PAGE
from tests.support.league_parents import SCHOLARS_PAGE
from tests.support.listings import (
    AUTUMN_LEAGUE_PAGE,
    autumn_league,
    create_head_to_head,
    create_league_parent,
    create_wager,
)
from tests.support.outside_services import OutsideServices
from tests.support.passes import create_lan
from tests.support.responses import json_object

# Who a listing's page says hosts it, and whether it has an owner. Tournaments' pages are in
# test_information_pages.py.


async def list_lan(owner: Account | None, host: Account | None) -> None:
    await create_lan(name="Friday Cup", path="/friday-cup", owner=owner, host=host)


async def list_convention(owner: Account | None, host: Account | None) -> None:
    await create_lan(
        name="Friday Cup", path="/friday-cup", game="Conventions", owner=owner, host=host
    )


async def list_league(owner: Account | None, host: Account | None) -> None:
    await autumn_league(owner=owner, host_profile_id=host.profile_id if host else None)


async def list_league_parent(owner: Account | None, host: Account | None) -> None:
    await create_league_parent(
        name="Scholars League", path="/scholars-league", game="Halo", owner=owner, host=host
    )


def list_platform(
    create: Callable[..., Awaitable[uuid.UUID]],
) -> Callable[[Account | None, Account | None], Awaitable[None]]:
    async def list_one(owner: Account | None, host: Account | None) -> None:
        await create(
            name="Cash Matches",
            path="/cash-matches",
            game="Halo",
            url="https://cash.example.com",
            owner=owner,
            host=host,
        )

    return list_one


type ListOne = Callable[[Account | None, Account | None], Awaitable[None]]
every_listing = pytest.mark.parametrize(
    ("list_one", "page_url"),
    [
        (list_lan, LAN_PAGE),
        (list_convention, LAN_PAGE),
        (list_league, AUTUMN_LEAGUE_PAGE),
        (list_league_parent, SCHOLARS_PAGE),
        (list_platform(create_wager), "/events/wagers/Halo/cash-matches"),
        (list_platform(create_head_to_head), "/events/head-to-head/Halo/cash-matches"),
    ],
    ids=["LAN", "convention", "league", "League Parent", "wager", "head-to-head"],
)


@every_listing
async def test_a_listings_page_shows_its_host(
    client: httpx.AsyncClient, list_one: ListOne, page_url: str
):
    host = await create_account("host")
    await list_one(host, host)

    page = json_object(await client.get(page_url))

    assert page["host"] == {
        "type": "host",
        "username": host.username,
        "public_id": host.profile_public_id,
        "profile_picture": None,
    }
    assert page["has_owner"] is True


@every_listing
async def test_a_listings_page_says_it_has_an_owner_but_never_who(
    client: httpx.AsyncClient, list_one: ListOne, page_url: str
):
    owner = await create_account("host")
    await list_one(owner, None)

    response = await client.get(page_url)

    page = json_object(response)
    assert (page["host"], page["has_owner"]) == (None, True)
    for identity in (str(owner.id), owner.email, owner.username, owner.profile_public_id):
        assert identity not in response.text


@every_listing
async def test_a_listing_nobody_has_claimed_has_no_host_or_owner(
    client: httpx.AsyncClient, list_one: ListOne, page_url: str
):
    await list_one(None, None)

    page = json_object(await client.get(page_url))

    assert (page["host"], page["has_owner"]) == (None, False)


@every_listing
async def test_a_hosts_new_name_then_deleted_profile_show_on_the_next_load(
    client: httpx.AsyncClient,
    outside_services: OutsideServices,
    fake_openai: FakeOpenAI,
    list_one: ListOne,
    page_url: str,
):
    outside_services.allow("supabase.invalid", FakeSupabase())
    host = await create_account("host")
    await add_player_profile(host)
    async with AsyncSessionLocal.begin() as db:
        # Renaming returns the profile's settings, which are here.
        db.add(Hosts(profile_id=host.profile_id, organization="Cup Hosts", host_country="US"))
    # Owned by another account, as a profile can't go while its account has an unfinished event.
    await list_one(await create_account("host"), host)
    json_object(await client.get(page_url))

    json_object(
        await client.patch(
            "/users/me/profiles/host/username",
            json={"username": "RenamedHost"},
            headers=host.headers,
        )
    )
    renamed = json_object(await client.get(page_url))
    json_object(await client.delete("/users/me/profiles/host", headers=host.headers))
    deleted = json_object(await client.get(page_url))

    assert renamed["host"]["username"] == "RenamedHost"
    assert (deleted["host"], deleted["has_owner"]) == (None, True)
