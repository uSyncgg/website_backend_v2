from typing import Any

import httpx
import pytest

from tests.support.accounts import Account, create_account, create_staff
from tests.support.completed_events import complete_event
from tests.support.converting import listed_tournament
from tests.support.event_images import DEFAULT_BANNER, LAN_HEADER, OTHER_HEADER
from tests.support.event_records import stored_bracket
from tests.support.hosted_events import (
    ENTRY_FUNDED,
    GUARANTEED,
    add_entries,
    cancel_as_host,
    create_event,
    entry_ids,
    posted,
    seed_and_publish,
)
from tests.support.information_pages import LAN_PAGE, TOURNAMENT_PAGE
from tests.support.listed_brackets import create_bracket
from tests.support.money import fund_wallet
from tests.support.passes import add_tier, create_lan
from tests.support.responses import json_object
from tests.support.staff_listings import STAFF_TOURNAMENT, post_listing
from tests.support.whole_events import cancel

# A LAN's or tournament's information page, found by its path however the event is hosted. What a
# listed one shows is in test_listing_responses.py and test_publishing_listed_events.py.


async def page_at(client: httpx.AsyncClient, url: str) -> dict[str, Any]:
    return json_object(await client.get(url))


async def posted_lan(client: httpx.AsyncClient, host: Account, **settings: Any) -> str:
    return await posted(client, host, eventType="lan", **{"game": "rocket_league"} | settings)


async def test_a_hosted_lan_has_an_information_page(client: httpx.AsyncClient):
    host = await create_account("host")
    public_id = await posted_lan(
        client,
        host,
        description="Bring a pad.\n\nDoors open at 9.",
        venue="Toledo, OH",
        **ENTRY_FUNDED,
    )

    page = await page_at(client, LAN_PAGE)

    assert page == {
        "event_id": (await stored_bracket(public_id))["event_id"],
        "hosting": "hosted",
        "bracket_public_id": public_id,
        "host": {
            "type": "host",
            "username": host.username,
            "public_id": host.profile_public_id,
            "profile_picture": None,
        },
        "has_owner": True,
        "name": "Friday Cup",
        "date": "January 1, 2030",
        "location": "Toledo, OH",
        "details": ["Bring a pad.", "Doors open at 9.", "4v4"],
        "fee_details": ["$5.00 per player", "Prize pool based on entrants"],
        "url": f"https://www.usync.gg/brackets/{public_id}",
        "header_img": LAN_HEADER,
        "banner_img": DEFAULT_BANNER,
        "header_img_is_default": True,
        "verified": False,
        "stage": "registration",
        "archived": False,
        "path": "/friday-cup",
        "lat": 0,
        "long": 0,
        "pin_is_approximate": False,
        "game": "Rocket League",
        "seo_title": "Friday Cup - Rocket League",
        "seo_description": "4v4 Rocket League LAN in Toledo, OH, January 1, 2030."
        " Bring a pad. Doors open at 9.",
        "usync_pass": False,
        "passes_on_sale": False,
        "team_size": "4v4",
        "staff_fee_details": [],
        "entry_fee_cents": 500,
        "entry_fee_text": None,
        "prize_cents": None,
        "prize_basis": "entrant_based",
        "prize_text": None,
    }


@pytest.mark.parametrize(
    ("settings", "fee_details"),
    [
        ({}, ["Free entry"]),
        (GUARANTEED, ["Free entry", "$100.00 prize pool, guaranteed"]),
        ({"prize": "A trophy"}, ["Free entry", "A trophy"]),
        ({"entryFee": "$25.00", "payments": {"enabled": True}}, ["$25.00"]),
    ],
    ids=["free", "guaranteed", "prize in the host's words", "sells passes"],
)
async def test_a_hosted_lan_shows_what_it_costs_and_pays(
    client: httpx.AsyncClient, settings: dict[str, Any], fee_details: list[str]
):
    host = await create_account("host")
    await fund_wallet(host, deposited_cents=10_000)

    await posted_lan(client, host, **settings)

    assert (await page_at(client, LAN_PAGE))["fee_details"] == fee_details


async def test_a_hosted_lan_in_the_evening_shows_the_day_it_starts_in_america(
    client: httpx.AsyncClient,
):
    host = await create_account("host")

    await posted_lan(client, host, startsAt="2030-01-05T03:00:00Z")

    assert (await page_at(client, LAN_PAGE))["date"] == "January 4, 2030"


async def test_a_hosted_tournament_has_an_information_page(client: httpx.AsyncClient):
    host = await create_account("host")
    public_id = await posted(
        client,
        host,
        platform="console_only",
        description="Bring a pad.",
        **ENTRY_FUNDED,
    )

    page = await page_at(client, TOURNAMENT_PAGE)

    assert page == {
        "event_id": (await stored_bracket(public_id))["event_id"],
        "hosting": "hosted",
        "bracket_public_id": public_id,
        "name": "Friday Cup",
        "description": "Bring a pad.",
        "host": {
            "type": "host",
            "username": host.username,
            "public_id": host.profile_public_id,
            "profile_picture": None,
        },
        "has_owner": True,
        "game": "Call of Duty",
        "game_title": "Black Ops 7",
        "game_mode": "Hardpoint",
        "platform": "console_only",
        "team_size": "4v4",
        "best_of": 3,
        "regions": [],
        "skills": [],
        "details": ["Bring a pad.", "4v4"],
        "fee_details": ["$5.00 per player", "Prize pool based on entrants"],
        "staff_fee_details": [],
        "starts_at": "2030-01-01T18:00:00Z",
        "end_date": None,
        "timezone": None,
        "entry_fee_cents": 500,
        "entry_fee_text": None,
        "prize_text": None,
        "prize_cents": None,
        "prize_basis": "entrant_based",
        "url": f"https://www.usync.gg/brackets/{public_id}",
        "header_img": OTHER_HEADER,
        "banner_img": DEFAULT_BANNER,
        "header_img_is_default": True,
        "verified": False,
        "stage": "registration",
        "path": "/friday-cup",
        "seo_title": "Friday Cup - Call of Duty",
        "seo_description": "4v4 Call of Duty tournament, January 1, 2030. Bring a pad.",
    }


@pytest.mark.parametrize(
    ("event_type", "url"), [("lan", LAN_PAGE), ("tournament", TOURNAMENT_PAGE)]
)
@pytest.mark.parametrize(
    ("settings", "money"),
    [
        ({}, (0, None, None)),
        (GUARANTEED, (0, 10_000, "guaranteed")),
        ({"entryFee": "$25.00", "payments": {"enabled": True}}, (None, None, None)),
    ],
    ids=["free", "guaranteed", "sells passes"],
)
async def test_a_hosted_events_page_has_its_entry_fee_and_prize(
    client: httpx.AsyncClient,
    event_type: str,
    url: str,
    settings: dict[str, Any],
    money: tuple[int | None, int | None, str | None],
):
    host = await create_account("host")
    await fund_wallet(host, deposited_cents=10_000)

    await posted(client, host, eventType=event_type, **settings)

    page = await page_at(client, url)
    assert (page["entry_fee_cents"], page["prize_cents"], page["prize_basis"]) == money


@pytest.mark.parametrize(
    ("event_type", "url"), [("lan", LAN_PAGE), ("tournament", TOURNAMENT_PAGE)]
)
@pytest.mark.parametrize("wallet_money", [{}, ENTRY_FUNDED], ids=["free", "with an entry fee"])
async def test_a_hosted_event_shows_what_its_host_says_of_its_fee_and_prize(
    client: httpx.AsyncClient, wallet_money: dict[str, Any], event_type: str, url: str
):
    host = await create_account("host")

    await posted(
        client,
        host,
        eventType=event_type,
        entryFee="$10 at the door",
        prize="A trophy",
        **wallet_money,
    )

    page = await page_at(client, url)
    assert (page["entry_fee_text"], page["prize_text"]) == ("$10 at the door", "A trophy")


@pytest.mark.parametrize(
    ("event_type", "url"), [("lan", LAN_PAGE), ("tournament", TOURNAMENT_PAGE)]
)
async def test_a_hosted_events_page_follows_its_stage(
    client: httpx.AsyncClient, event_type: str, url: str
):
    event = await create_event(name="Friday Cup", event_type=event_type)
    entries = await add_entries(event, 2)
    assert (await page_at(client, url))["stage"] == "registration"

    await complete_event(event, entries)

    assert (await page_at(client, url))["stage"] == "complete"


@pytest.mark.parametrize(("entry_fee_cents", "archived"), [(None, True), (500, False)])
async def test_a_completed_hosted_lan_is_a_past_event_unless_it_owes_prizes(
    client: httpx.AsyncClient, entry_fee_cents: int | None, archived: bool
):
    event = await create_event(name="Friday Cup", event_type="lan", entry_fee_cents=entry_fee_cents)
    await complete_event(event, await add_entries(event, 2))

    page = await page_at(client, LAN_PAGE)

    assert (page["stage"], page["archived"]) == ("complete", archived)


@pytest.mark.parametrize(
    ("event_type", "url"), [("lan", LAN_PAGE), ("tournament", TOURNAMENT_PAGE)]
)
async def test_a_cancelled_hosted_event_keeps_its_page(
    client: httpx.AsyncClient, event_type: str, url: str
):
    event = await create_event(name="Friday Cup", event_type=event_type)
    json_object(await cancel_as_host(client, event))

    page = await page_at(client, url)

    assert (page["stage"], page["bracket_public_id"]) == ("cancelled", event.public_id)


async def test_a_path_is_only_found_for_its_own_type_of_event(client: httpx.AsyncClient):
    host = await create_account("host")
    await posted(client, host, name="Online Cup")
    await posted_lan(client, host, name="Venue Cup")

    for url in (
        "/events/lans/online-cup/information",
        "/events/tournaments/venue-cup/information",
    ):
        assert (await client.get(url)).status_code == 404, url


async def test_a_staff_built_bracket_isnt_on_its_lans_information_page(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan(path="/friday-cup")
    await add_tier(lan, requires_team=True, team_size=2)
    json_object(await create_bracket(client, staff, lan), 201)

    page = await page_at(client, LAN_PAGE)

    assert (page["hosting"], page["bracket_public_id"]) == ("listed", None)


async def test_a_hosted_lans_bracket_link_shows_once_its_bracket_is_published(
    client: httpx.AsyncClient,
):
    """The live site asks for it on every LAN's page, and shows an error if it's refused."""

    event = await create_event(name="Friday Cup", event_type="lan")
    entries = await add_entries(event, 4)
    link = "/events/lans/friday-cup/bracket"
    before = await client.get(link)

    await seed_and_publish(client, event, entry_ids(entries), event.host)

    assert (before.status_code, before.json()) == (200, None)
    assert await page_at(client, link) == {"public_id": event.public_id, "status": "published"}


async def test_a_tournaments_page_says_whether_it_has_an_owner_but_never_who(
    client: httpx.AsyncClient,
):
    owner = await create_account("host")
    owned = await listed_tournament(client, owner, name="Owned Cup")
    json_object(await post_listing(client, await create_staff(), STAFF_TOURNAMENT), 201)

    owned_page = await page_at(client, "/events/tournaments/owned-cup/information")
    ownerless_page = await page_at(client, TOURNAMENT_PAGE)

    assert (owned_page["event_id"], owned_page["has_owner"]) == (owned, True)
    assert str(owner.id) not in str(owned_page)
    assert ownerless_page["has_owner"] is False


async def test_the_sitemap_has_hosted_events_until_theyre_cancelled(client: httpx.AsyncClient):
    host = await create_account("host")
    # So the sitemap is cached without them.
    assert "-cup" not in (await client.get("/sitemap.xml")).text

    tournament = await posted(client, host, name="Online Cup")
    lan = await posted_lan(client, host)

    sitemap = (await client.get("/sitemap.xml")).text
    assert "https://www.usync.gg/lans/friday-cup<" in sitemap
    assert "https://www.usync.gg/tournaments/online-cup<" in sitemap
    # ADR 0003: search engines are only sent to Event Pages.
    assert "/brackets/" not in sitemap

    json_object(await cancel(client, tournament, host))
    json_object(await cancel(client, lan, host))

    assert "-cup" not in (await client.get("/sitemap.xml")).text


async def test_the_sitemap_has_a_listed_tournament_until_its_cancelled(client: httpx.AsyncClient):
    host = await create_account("host")
    assert "friday-cup" not in (await client.get("/sitemap.xml")).text

    event_id = await listed_tournament(client, host)

    url = "<loc>https://www.usync.gg/tournaments/friday-cup</loc>"
    assert (await client.get("/sitemap.xml")).text.count(url) == 1

    json_object(await cancel(client, event_id, host))

    assert "friday-cup" not in (await client.get("/sitemap.xml")).text
