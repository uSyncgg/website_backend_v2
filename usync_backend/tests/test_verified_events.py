import uuid
from typing import Any, Protocol

import httpx
import pytest

from tests.support.accounts import Account, create_account, create_staff, set_verified
from tests.support.event_drafts import (
    LISTED_CONVENTION,
    LISTED_LAN,
    LISTED_TOURNAMENT,
    draft_of,
    publish,
    published,
)
from tests.support.hosted_events import (
    create_event,
    discover,
    event_page,
    hosted_events,
    posted,
)
from tests.support.information_pages import LAN_PAGE, TOURNAMENT_PAGE
from tests.support.listings import create_league
from tests.support.passes import Lan, create_lan
from tests.support.responses import json_list, json_object
from tests.support.whole_events import cached_listings_with

# An event with a host is verified while its host is. Only one with no host has its own flag.


@pytest.mark.parametrize(
    ("form", "url"),
    [
        (LISTED_LAN, LAN_PAGE),
        (LISTED_CONVENTION, LAN_PAGE),
        (LISTED_TOURNAMENT, TOURNAMENT_PAGE),
    ],
    ids=["LAN", "convention", "tournament"],
)
async def test_a_published_listed_event_is_verified_while_its_host_is(
    client: httpx.AsyncClient, form: dict[str, Any], url: str
):
    host = await create_account("host")
    await published(client, host, form)

    async def is_verified() -> bool:
        verified: bool = json_object(await client.get(url))["verified"]
        return verified

    assert await is_verified() is False
    await set_verified(host)
    assert await is_verified() is True
    await set_verified(host, False)
    assert await is_verified() is False


async def test_a_verified_hosts_new_listing_is_in_the_cached_listings_right_away(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    await set_verified(host)
    draft_id = await draft_of(client, host, LISTED_LAN)
    lan = Lan(event_id=uuid.UUID(draft_id), slug="friday-cup")
    assert await cached_listings_with(client, lan) == set()

    await publish(client, host, draft_id)

    assert await cached_listings_with(client, lan) == {"game", "type", "sitemap"}


class CreateListing(Protocol):
    async def __call__(self, name: str, *, host: Account | None, verified: bool) -> None: ...


async def create_halo_league(name: str, *, host: Account | None, verified: bool) -> None:
    await create_league(
        name=name,
        path=f"/{name}",
        game="Halo",
        url="https://example.com",
        team_size="4v4",
        seasonality="Fall",
        region="NA",
        host_profile_id=host.profile_id if host else None,
        verified=verified,
    )


async def create_halo_lan(name: str, *, host: Account | None, verified: bool) -> None:
    await create_lan(name=name, path=f"/{name}", host=host, verified=verified)


@pytest.mark.parametrize(
    ("create_listing", "event_type"),
    [(create_halo_lan, "lans"), (create_halo_league, "leagues")],
    ids=["LANs", "leagues"],
)
async def test_listings_go_by_the_host_and_by_their_own_flag_only_without_one(
    client: httpx.AsyncClient, create_listing: CreateListing, event_type: str
):
    verified_host, unverified_host = await create_account("host"), await create_account("host")
    await set_verified(verified_host)
    # The unverified ones first, so that only sorting can put them last.
    await create_listing("flag-on-unverified-host", host=unverified_host, verified=True)
    await create_listing("flag-off-no-host", host=None, verified=False)
    await create_listing("flag-off-verified-host", host=verified_host, verified=False)
    await create_listing("flag-on-no-host", host=None, verified=True)
    verified = {"flag-off-verified-host", "flag-on-no-host"}
    unverified = {"flag-on-unverified-host", "flag-off-no-host"}

    listed = json_list(await client.get(f"/events/{event_type}/Halo"))
    assert {event["name"] for event in listed[:2]} == verified
    assert {event["name"] for event in listed[2:]} == unverified
    assert [event["verified"] for event in listed] == [True, True, False, False]

    for url in ("/events/Halo/verified", f"/events/{event_type}/verified/event/type"):
        in_list = json_object(await client.get(url))[f"{event_type[:-1]}_events"]
        assert {event["name"] for event in in_list} == verified
        assert all(event["verified"] for event in in_list)

    staff = await create_staff(can_manage_money=False)
    on_dashboard = json_object(await client.get("/admin/events", headers=staff.headers))["events"]
    assert {event["name"]: event["verified"] for event in on_dashboard} == {
        name: name in verified for name in verified | unverified
    }


async def test_a_hosted_event_is_verified_wherever_its_shown_while_its_host_is(
    client: httpx.AsyncClient,
):
    event = await create_event(event_type="lan", name="Friday Cup")
    host = event.host

    async def shown_as_verified() -> list[bool]:
        on_profile = await client.get(f"/brackets/profile/{host.profile_public_id}")
        shown = [
            await event_page(client, event),
            *await hosted_events(client, host),
            *json_object(on_profile)["events"],
            *await discover(client, "call_of_duty", "lan"),
            json_object(await client.get(LAN_PAGE)),
        ]
        return [each["verified"] for each in shown]

    assert await shown_as_verified() == [False] * 5
    await set_verified(host)
    assert await shown_as_verified() == [True] * 5
    await set_verified(host, False)
    assert await shown_as_verified() == [False] * 5


async def test_a_verified_hosts_new_event_is_verified_at_once_and_stays_so_when_edited(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    await set_verified(host)
    public_id = await posted(client, host)

    edited = await client.patch(
        f"/brackets/{public_id}", json={"description": "Bring a pad."}, headers=host.headers
    )

    page = json_object(edited)
    assert (page["description"], page["verified"]) == ("Bring a pad.", True)
