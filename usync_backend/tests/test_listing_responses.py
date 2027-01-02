from datetime import UTC, date, datetime, time
from typing import Any
from unittest.mock import ANY
from xml.etree import ElementTree

import httpx
import pytest

from tests.support.accounts import create_account, create_staff
from tests.support.event_images import LAN_HEADER, OTHER_HEADER
from tests.support.listed_brackets import create_bracket
from tests.support.listings import (
    UNCLAIMED,
    create_head_to_head,
    create_league,
    create_league_parent,
    create_wager,
    make_league_hosted,
)
from tests.support.passes import add_tier, create_lan, make_lan_hosted

# What the live frontend gets for listings. Each response is checked whole, so a field that's
# lost, renamed or changed fails here. Only LAN date wording is left out (ANY): it's checked once,
# in test_a_lans_dates_are_worded_the_same_everywhere. Pages with a host or owner are in
# test_listing_hosts.py.

LAN: dict[str, Any] = {
    "name": "Frag Fest",
    "location": "Columbus, OH",
    "details": ["Double elimination", "Bring your own controller"],
    "fee_details": ["$120 per team", "$20 venue fee"],
    "url": "https://fragfest.example.com",
    "header_img": "https://images.example.com/frag-header.png",
    "banner_img": "https://images.example.com/frag-banner.png",
    "verified": False,
    "archived": False,
    "path": "/frag-fest",
    "lat": 39.96,
    "long": -82.99,
    "game": "Halo",
    "seo_title": "Frag Fest | uSync",
    "seo_description": "A Halo LAN in Columbus",
    "usync_pass": True,
}
CONVENTION = LAN | {
    "name": "Comic Weekend",
    "path": "/comic-weekend",
    "game": "Conventions",
    "usync_pass": False,
}
LEAGUE: dict[str, Any] = {
    "name": "Ladder League",
    "seasonality": "Fall 2026",
    "seasons": [],
    "season_text": "Fall 2026",
    "start_date": None,
    "end_date": None,
    "timezone": None,
    "details": ["8 week season", "Playoffs for the top 8"],
    "region": "NA",
    "team_size": "4v4",
    "fee_details": ["$40 per team"],
    "url": "https://ladder.example.com",
    "header_img": "https://images.example.com/ladder-header.png",
    "banner_img": "https://images.example.com/ladder-banner.png",
    "verified": False,
    "path": "/ladder-league",
    "group": None,
    "is_hs": False,
    "is_college": True,
    "seo_title": "Ladder League | uSync",
    "seo_description": "A Halo league with playoffs",
    "game": "Halo",
}
# Older league parents' paths are stored without the leading slash that every other listing's has.
LEAGUE_PARENT: dict[str, Any] = {
    "name": "Scholars League",
    "banner_img": "https://images.example.com/scholars-banner.png",
    "header_img": "https://images.example.com/scholars-header.png",
    "verified": False,
    "path": "scholars-league",
    "game": "Halo",
    "is_hs": True,
    "is_college": False,
    "seo_title": None,
    "seo_description": "High school Halo",
}
DIVISION = LEAGUE | {
    "name": "Scholars League Gold",
    "path": "/scholars-league/gold",
    "group": "Scholars League",
}
PLATFORM: dict[str, Any] = {
    "name": "Cash Matches",
    "fee_details": ["10% of the pot"],
    "details": ["Matches start within 5 minutes"],
    "restrictions": {"age": "18+", "regions": ["US", "CA"]},
    "availability": ["PC", "Xbox"],
    "url": "https://cash.example.com",
    "header_img": "https://images.example.com/cash-header.png",
    "banner_img": "https://images.example.com/cash-banner.png",
    "verified": False,
    "path": "/cash-matches",
    "seo_title": None,
    "seo_description": None,
    "game": "Halo",
}
VERIFIED = {"verified": True, "name": "Verified Pick", "path": "/verified-pick"}
LAST_YEAR = date(2025, 1, 1)
OTHER_GAME = {"game": "Valorant", "name": "Other Game", "path": "/other-game"}


@pytest.fixture(params=["signed out", "signed in"])
async def visitor(request: pytest.FixtureRequest, client: httpx.AsyncClient) -> httpx.AsyncClient:
    """Both get the same: listing details have been public since the details gate was reverted."""

    if request.param == "signed in":
        client.headers.update((await create_account()).headers)
    return client


async def get(client: httpx.AsyncClient, url: str) -> Any:
    response = await client.get(url)
    assert response.status_code == 200, response.text
    return response.json()


def shown_header(event: dict[str, Any], default: str) -> dict[str, Any]:
    """Only a Verified Event shows its own Header Image."""

    if event["verified"]:
        return {"header_img_is_default": False}
    return {"header_img": default, "header_img_is_default": True}


async def list_lan(*, past: bool = False, **fields: Any) -> dict[str, Any]:
    """Lists a LAN that's upcoming, or over, and returns how every page should show it."""

    lan = LAN | fields
    dates = {"first_day": LAST_YEAR} if past else {}
    return (
        lan
        | shown_header(lan, LAN_HEADER)
        | {
            "event_id": str((await create_lan(**lan, **dates)).event_id),
            "date": ANY,
            "stage": "complete" if past else "upcoming",
            "archived": past,
            "pin_is_approximate": False,
        }
    )


def stored_league(league: dict[str, Any]) -> dict[str, Any]:
    """A league with old season text as create_league takes it, from how its page shows it."""

    return {
        name: value
        for name, value in league.items()
        if name not in ("season_text", "start_date", "end_date", "timezone")
    }


async def list_league(**fields: Any) -> dict[str, Any]:
    """Lists a league with no start time, and returns how every page should show it."""

    league = LEAGUE | fields
    return (
        league
        | shown_header(league, OTHER_HEADER)
        | {
            "event_id": str(await create_league(**stored_league(league))),
            "stage": "upcoming",
        }
    )


async def list_wager(**fields: Any) -> dict[str, Any]:
    wager = PLATFORM | fields
    return wager | {"event_id": str(await create_wager(**wager))}


async def list_head_to_head(**fields: Any) -> dict[str, Any]:
    platform = PLATFORM | fields
    return platform | {"event_id": str(await create_head_to_head(**platform))}


async def list_league_parent(**fields: Any) -> dict[str, Any]:
    """Lists a league parent, and returns how the verified events show it: without divisions."""

    parent = LEAGUE_PARENT | fields
    return parent | {"event_id": str(await create_league_parent(**parent)), "leagues": []}


def with_divisions(parent: dict[str, Any], divisions: list[dict[str, Any]]) -> dict[str, Any]:
    """How a game's leagues show a league parent: with its divisions, but without its id."""

    return parent | {"event_id": None, "leagues": divisions}


# ---- LANs ------------------------------------------------------------------------


async def test_a_games_lans_are_listed_verified_first_without_past_ones(
    visitor: httpx.AsyncClient,
):
    lan = await list_lan()
    verified = await list_lan(**VERIFIED)
    await list_lan(past=True, path="/last-year")
    await list_lan(**OTHER_GAME)
    await list_lan(**CONVENTION)

    assert await get(visitor, "/events/lans/Halo") == [verified, lan]


async def test_all_lans_lists_every_game_and_conventions_without_past_ones(
    visitor: httpx.AsyncClient,
):
    lan = await list_lan()
    other_game = await list_lan(**OTHER_GAME)
    convention = await list_lan(**CONVENTION)
    verified = await list_lan(**VERIFIED)
    await list_lan(past=True, path="/last-year")

    listed = await get(visitor, "/events/all_lans")

    assert listed[0] == verified
    assert sorted(listed[1:], key=lambda lan: lan["name"]) == [convention, lan, other_game]


async def test_conventions_are_listed_under_their_own_name(visitor: httpx.AsyncClient):
    convention = await list_lan(**CONVENTION)
    await list_lan()

    assert await get(visitor, "/events/lans/Conventions") == [convention]


@pytest.mark.parametrize(
    "fields", [{}, {"past": True}, CONVENTION], ids=["LAN", "past LAN", "convention"]
)
async def test_a_lan_has_its_own_page(visitor: httpx.AsyncClient, fields: dict[str, Any]):
    lan = await list_lan(**fields)

    information = await get(visitor, f"/events/lans{lan['path']}/information")
    assert information == lan | UNCLAIMED | {
        "hosting": "listed",
        "bracket_public_id": None,
        "passes_on_sale": False,
        "team_size": None,
        "staff_fee_details": lan["fee_details"],
        "entry_fee_cents": None,
        "entry_fee_text": None,
        "prize_cents": None,
        "prize_basis": None,
        "prize_text": None,
    }
    assert await get(visitor, f"/events/lans/{lan['game']}{lan['path']}") == lan


@pytest.mark.parametrize(
    ("first_day", "last_day", "dates"),
    [
        (date(2030, 8, 9), date(2030, 8, 9), "August 9, 2030"),
        (date(2030, 9, 4), date(2030, 9, 6), "September 4 - 6, 2030"),
        (date(2030, 10, 30), date(2030, 11, 1), "October 30 - November 1, 2030"),
        (date(2030, 12, 31), date(2031, 1, 2), "December 31, 2030 - January 2, 2031"),
    ],
)
async def test_a_lans_dates_are_worded_the_same_everywhere(
    client: httpx.AsyncClient, first_day: date, last_day: date, dates: str
):
    """The only check of LAN date wording among the listing responses."""

    await create_lan(**LAN | {"verified": True}, first_day=first_day, last_day=last_day)

    [by_game] = await get(client, "/events/lans/Halo")
    [anywhere] = await get(client, "/events/all_lans")
    page = await get(client, "/events/lans/frag-fest/information")
    page_by_game = await get(client, "/events/lans/Halo/frag-fest")
    [verified_by_game] = (await get(client, "/events/Halo/verified"))["lan_events"]
    [verified_by_type] = (await get(client, "/events/lans/verified/event/type"))["lan_events"]

    shown = [by_game, anywhere, page, page_by_game, verified_by_game, verified_by_type]
    assert [lan["date"] for lan in shown] == [dates] * 6


@pytest.mark.parametrize(
    ("timezone", "start_time"), [("Pacific/Honolulu", time(20)), ("Australia/Sydney", time(6))]
)
async def test_a_lans_dates_are_the_ones_at_the_venue(
    client: httpx.AsyncClient, timezone: str, start_time: time
):
    """Both start on another day in UTC."""

    await create_lan(**LAN, first_day=date(2026, 9, 4), start_time=start_time, timezone=timezone)

    page = await get(client, "/events/lans/frag-fest/information")

    assert page["date"] == "September 4, 2026"


async def test_a_lan_without_coordinates_is_shown_at_0_0(client: httpx.AsyncClient):
    await create_lan(path="/somewhere")

    page = await get(client, "/events/lans/somewhere/information")

    assert (page["lat"], page["long"]) == (0.0, 0.0)


async def test_a_cancelled_lan_isnt_listed_but_keeps_its_page(client: httpx.AsyncClient):
    await create_lan(**LAN, cancelled_at=datetime(2026, 9, 1, tzinfo=UTC))

    assert await get(client, "/events/lans/Halo") == []
    page = await get(client, "/events/lans/frag-fest/information")
    assert (page["name"], page["stage"]) == ("Frag Fest", "cancelled")


async def test_a_listed_lan_can_be_claimed(client: httpx.AsyncClient):
    lan = await create_lan(**LAN)
    host = await create_account("host")
    client.headers.update(host.headers)

    assert await get(client, f"/host/event-claims/events/{lan.event_id}") == {
        "event_id": str(lan.event_id),
        "name": "Frag Fest",
        "event_type": "lan",
        "kind": "lan",
        "owned": False,
        "pending_claim": False,
        "cancelled": False,
        "last_refusal": None,
    }


async def test_a_hosted_lan_isnt_shown_claimed_or_sold_as_a_listing(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan(**LAN | {"verified": True})
    await add_tier(lan)
    await make_lan_hosted(lan)
    client.headers.update(staff.headers)

    assert await get(client, "/events/lans/Halo") == []
    assert await get(client, "/events/all_lans") == []
    assert (await get(client, "/events/Halo/verified"))["lan_events"] == []
    assert (await get(client, "/events/lans/verified/event/type"))["lan_events"] == []
    assert (await get(client, "/admin/events"))["events"] == []
    assert (await get(client, "/admin/passes/events"))["events"] == []
    for url in (
        "/events/lans/Halo/frag-fest",
        "/pass-orders/event/frag-fest/passes",
        f"/admin/passes/events/{lan.event_id}",
        f"/host/event-claims/events/{lan.event_id}",
    ):
        assert (await client.get(url)).status_code == 404, url
    assert (await create_bracket(client, staff, lan)).status_code == 404


# ---- leagues ---------------------------------------------------------------------


async def test_a_games_leagues_are_listed_verified_first(visitor: httpx.AsyncClient):
    league = await list_league()
    verified = await list_league(**VERIFIED)
    await list_league(**OTHER_GAME)

    assert await get(visitor, "/events/leagues/Halo") == [verified, league]


async def test_a_league_has_its_own_page(visitor: httpx.AsyncClient):
    league = await list_league()

    assert (
        await get(visitor, "/events/leagues/Halo/ladder-league/information") == league | UNCLAIMED
    )
    assert await get(visitor, "/events/leagues/Halo/ladder-league") == league


async def test_a_league_with_a_size_range_keeps_the_range_as_text(visitor: httpx.AsyncClient):
    league = await list_league(team_size="2v2 / 3v3")

    assert await get(visitor, "/events/leagues/Halo") == [league]
    assert (
        await get(visitor, "/events/leagues/Halo/ladder-league/information") == league | UNCLAIMED
    )
    assert await get(visitor, "/events/leagues/Halo/ladder-league") == league


async def test_divisions_are_listed_inside_their_league_parent(visitor: httpx.AsyncClient):
    parent = await list_league_parent()
    division = await list_league(**DIVISION)
    league = await list_league()
    await list_league_parent(name="Empty League", path="empty-league")

    assert await get(visitor, "/events/leagues/Halo") == [
        with_divisions(parent, [division]),
        league,
    ]


async def test_a_league_parents_page_has_its_divisions(visitor: httpx.AsyncClient):
    parent = await list_league_parent()
    gold = await list_league(**DIVISION)
    silver = await list_league(
        **DIVISION | {"name": "Scholars League Silver", "path": "/scholars-league/silver"}
    )
    await list_league()

    page = await get(visitor, "/events/leagues/Halo/scholars-league/information")
    children = await get(visitor, "/events/leagues/Halo/Scholars League/children")

    page["leagues"].sort(key=lambda league: league["name"])
    children.sort(key=lambda league: league["name"])
    assert page == parent | {"leagues": [gold, silver]} | UNCLAIMED
    assert children == [gold, silver]


async def test_a_division_has_its_own_page(visitor: httpx.AsyncClient):
    await list_league_parent()
    division = await list_league(**DIVISION)

    page = await get(visitor, "/events/leagues/Halo/scholars-league/gold/information")

    assert page == division | UNCLAIMED


@pytest.mark.parametrize(
    ("seasons", "seasonality"),
    [
        (["summer"], "Annual Summer Season"),
        (["spring", "fall"], "Annual Spring and Fall Seasons"),
        # In the order of the year, however they were picked.
        (["winter", "fall", "spring"], "Annual Spring, Fall, and Winter Seasons"),
        (
            ["spring", "summer", "fall", "winter"],
            "Annual Spring, Summer, Fall, and Winter Seasons",
        ),
    ],
)
async def test_the_live_site_gets_a_leagues_seasons_as_text(
    client: httpx.AsyncClient, seasons: list[str], seasonality: str
):
    await create_league(**stored_league(LEAGUE) | {"seasonality": None, "seasons": seasons})

    page = await get(client, "/events/leagues/Halo/ladder-league/information")

    assert (page["seasonality"], page["season_text"]) == (seasonality, None)
    year = ["spring", "summer", "fall", "winter"]
    assert page["seasons"] == sorted(seasons, key=year.index)


@pytest.mark.parametrize(
    ("dates", "seasonality"),
    [
        ({"starts_at": datetime(2030, 3, 1, 5, tzinfo=UTC)}, "March 1, 2030"),
        (
            {
                # Still February in Eastern.
                "starts_at": datetime(2030, 2, 28, 10, tzinfo=UTC),
                "end_date": date(2030, 4, 5),
                "timezone": "Pacific/Kiritimati",
            },
            "March 1 - April 5, 2030",
        ),
    ],
    ids=["only a start", "start and end"],
)
async def test_the_live_site_gets_the_dates_of_a_league_without_seasons(
    client: httpx.AsyncClient, dates: dict[str, Any], seasonality: str
):
    await create_league(**stored_league(LEAGUE) | {"seasonality": None} | dates)

    page = await get(client, "/events/leagues/Halo/ladder-league/information")

    assert (page["seasonality"], page["season_text"], page["seasons"]) == (seasonality, None, [])
    assert page["start_date"] == "2030-03-01"


async def test_a_listed_league_can_be_claimed(client: httpx.AsyncClient):
    league_id = await create_league(**stored_league(LEAGUE))
    host = await create_account("host")
    client.headers.update(host.headers)

    assert await get(client, f"/host/event-claims/events/{league_id}") == {
        "event_id": str(league_id),
        "name": "Ladder League",
        "event_type": "league",
        "kind": "league",
        "owned": False,
        "pending_claim": False,
        "cancelled": False,
        "last_refusal": None,
    }


async def test_a_hosted_league_isnt_shown_or_claimed_as_a_listing(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    league_id = await create_league(**stored_league(LEAGUE | {"verified": True}))
    await make_league_hosted(league_id)
    client.headers.update(staff.headers)

    assert await get(client, "/events/leagues/Halo") == []
    assert (await get(client, "/events/Halo/verified"))["league_events"] == []
    assert (await get(client, "/events/leagues/verified/event/type"))["league_events"] == []
    assert "ladder-league" not in (await client.get("/sitemap.xml")).text
    assert (await get(client, "/admin/events"))["events"] == []
    for url in (
        "/events/leagues/Halo/ladder-league/information",
        "/events/leagues/Halo/ladder-league",
        f"/host/event-claims/events/{league_id}",
    ):
        assert (await client.get(url)).status_code == 404, url


# ---- wagers and head-to-head -----------------------------------------------------


async def test_a_games_wagers_are_listed_verified_first(visitor: httpx.AsyncClient):
    wager = await list_wager()
    verified = await list_wager(**VERIFIED)
    await list_wager(**OTHER_GAME)

    assert await get(visitor, "/events/wagers/Halo") == [verified, wager]
    assert await get(visitor, "/events/wagers/Halo/cash-matches") == wager | UNCLAIMED


async def test_a_games_head_to_head_is_listed_verified_first(visitor: httpx.AsyncClient):
    platform = await list_head_to_head()
    verified = await list_head_to_head(**VERIFIED)
    await list_head_to_head(**OTHER_GAME)

    assert await get(visitor, "/events/head-to-head/Halo") == [verified, platform]
    assert await get(visitor, "/events/head-to-head/Halo/cash-matches") == platform | UNCLAIMED


# ---- unknown pages ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "detail"),
    [
        ("/events/lans/nowhere/information", "Event not found: /nowhere"),
        ("/events/leagues/Halo/nowhere/information", "Event not found: /nowhere"),
        ("/events/leagues/Halo/Nobody/children", "Parent does not exist: Nobody"),
        ("/events/wagers/Halo/nowhere", "Event not found: /nowhere"),
        ("/events/raffles/Halo/nowhere", "Unknown event type: raffles"),
    ],
)
async def test_an_unknown_page_isnt_found(client: httpx.AsyncClient, url: str, detail: str):
    response = await client.get(url)

    assert response.status_code == 404
    assert response.json() == {"detail": detail}


# ---- verified events -------------------------------------------------------------


async def test_a_games_verified_events_are_grouped_by_type(visitor: httpx.AsyncClient):
    parent = await list_league_parent(verified=True)
    await list_league(**DIVISION | {"verified": True})
    league = await list_league(**VERIFIED)
    wager = await list_wager(**VERIFIED)
    head_to_head = await list_head_to_head(**VERIFIED)
    lan = await list_lan(**VERIFIED)
    await list_lan(verified=True, past=True, path="/last-year")
    for list_unverified in (list_league, list_wager, list_head_to_head, list_lan):
        await list_unverified()
        await list_unverified(**OTHER_GAME, verified=True)

    assert await get(visitor, "/events/Halo/verified") == {
        "league_parent_events": [parent],
        "league_events": [league],
        "wager_events": [wager],
        "xp_events": [head_to_head],
        "lan_events": [lan],
    }


async def test_verified_conventions_are_grouped_under_their_own_name(visitor: httpx.AsyncClient):
    convention = await list_lan(**CONVENTION | {"verified": True})

    assert await get(visitor, "/events/Conventions/verified") == {
        "league_parent_events": [],
        "league_events": [],
        "wager_events": [],
        "xp_events": [],
        "lan_events": [convention],
    }


async def test_verified_events_of_one_type_come_from_every_game(visitor: httpx.AsyncClient):
    await list_league_parent(verified=True)
    await list_league(**DIVISION | {"verified": True})
    expected = {}
    for event_type, key, list_one in (
        ("leagues", "league_events", list_league),
        ("wagers", "wager_events", list_wager),
        ("head-to-head", "xp_events", list_head_to_head),
        ("lans", "lan_events", list_lan),
    ):
        await list_one()
        other_game = await list_one(**OTHER_GAME, verified=True)
        expected[event_type] = {key: [other_game, await list_one(**VERIFIED)]}

    for event_type, events in expected.items():
        shown = await get(visitor, f"/events/{event_type}/verified/event/type")
        for listed in shown.values():
            listed.sort(key=lambda event: event["name"])
        assert shown == events


async def test_a_verified_division_is_listed_if_its_parent_isnt_verified(
    visitor: httpx.AsyncClient,
):
    await list_league_parent()
    division = await list_league(**DIVISION | {"verified": True})

    by_game = await get(visitor, "/events/Halo/verified")

    assert by_game["league_parent_events"] == []
    assert by_game["league_events"] == [division]
    assert await get(visitor, "/events/leagues/verified/event/type") == {
        "league_events": [division]
    }


# ---- sitemap ---------------------------------------------------------------------


async def test_the_sitemap_has_every_listings_page_and_when_it_was_updated(
    visitor: httpx.AsyncClient,
):
    await create_league_parent(**LEAGUE_PARENT, updated_at=datetime(2026, 1, 1, 9))
    await create_league(**stored_league(DIVISION), updated_at=datetime(2026, 1, 2, 9))
    await create_league(**stored_league(LEAGUE), updated_at=datetime(2026, 1, 3, 9))
    await create_wager(**PLATFORM, updated_at=datetime(2026, 1, 4, 9))
    await create_head_to_head(
        **PLATFORM | {"path": "/scrims", "game": "Call of Duty"},
        updated_at=datetime(2026, 1, 5, 9),
    )
    await create_lan(**LAN, updated_at=datetime(2026, 1, 6, 9))
    await create_lan(
        **LAN | {"path": "/last-year", "archived": True}, updated_at=datetime(2026, 1, 7, 9)
    )
    await create_lan(**CONVENTION, updated_at=datetime(2026, 1, 8, 9, 30, 15))

    response = await visitor.get("/sitemap.xml")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/xml"
    sitemap = ElementTree.fromstring(response.content)
    namespace = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    assert sitemap.tag == f"{namespace}urlset"
    pages = [[(field.tag, field.text) for field in url] for url in sitemap]
    assert sorted(pages) == [
        [(f"{namespace}loc", f"https://www.usync.gg{path}"), (f"{namespace}lastmod", updated)]
        for path, updated in (
            ("/games/Call of Duty/scrims", "2026-01-05T09:00:00"),
            ("/games/Halo/cash-matches", "2026-01-04T09:00:00"),
            ("/games/Halo/ladder-league", "2026-01-03T09:00:00"),
            ("/games/Halo/scholars-league/gold", "2026-01-02T09:00:00"),
            # Not a real page: the league parent's path has no leading slash.
            ("/games/Haloscholars-league", "2026-01-01T09:00:00"),
            ("/lans/comic-weekend", "2026-01-08T09:30:15"),
            ("/lans/frag-fest", "2026-01-06T09:00:00"),
            ("/lans/last-year", "2026-01-07T09:00:00"),
        )
    ]


# ---- staff events list -----------------------------------------------------------


async def test_the_staff_events_list_has_every_listing_latest_update_first(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    owner = await create_account("host")
    parent_id = await create_league_parent(**LEAGUE_PARENT, updated_at=datetime(2026, 1, 1, 9))
    division_id = await create_league(**stored_league(DIVISION), updated_at=datetime(2026, 1, 6, 9))
    wager_id = await create_wager(**PLATFORM, updated_at=datetime(2026, 1, 3, 9))
    head_to_head_id = await create_head_to_head(**PLATFORM, updated_at=datetime(2026, 1, 4, 9))
    lan = await create_lan(
        **LAN | {"verified": True}, owner=owner, updated_at=datetime(2026, 1, 5, 9)
    )
    convention = await create_lan(**CONVENTION, updated_at=datetime(2026, 1, 2, 9))
    await create_lan(**LAN | {"path": "/last-year"}, first_day=LAST_YEAR)

    response = await client.get("/admin/events", headers=staff.headers)

    assert response.status_code == 200
    unclaimed = {
        "game": "Halo",
        "status": "approved",
        "verified": False,
        "host_owned": False,
        "updated_by": None,
    }
    assert response.json() == {
        "generated_at": ANY,
        "events": [
            unclaimed
            | {
                "id": str(division_id),
                "name": "Scholars League Gold",
                "event_type": "LEAGUE",
                "path": "/scholars-league/gold",
                "updated_at": "2026-01-06T09:00:00",
            },
            unclaimed
            | {
                "id": str(lan.event_id),
                "name": "Frag Fest",
                "event_type": "LAN",
                "path": "/frag-fest",
                "verified": True,
                "host_owned": True,
                "updated_at": "2026-01-05T09:00:00",
            },
            unclaimed
            | {
                "id": str(head_to_head_id),
                "name": "Cash Matches",
                "event_type": "XP",
                "path": "/cash-matches",
                "updated_at": "2026-01-04T09:00:00",
            },
            unclaimed
            | {
                "id": str(wager_id),
                "name": "Cash Matches",
                "event_type": "WAGER",
                "path": "/cash-matches",
                "updated_at": "2026-01-03T09:00:00",
            },
            unclaimed
            | {
                "id": str(convention.event_id),
                "name": "Comic Weekend",
                "event_type": "LAN",
                "game": "Conventions",
                "path": "/comic-weekend",
                "updated_at": "2026-01-02T09:00:00",
            },
            unclaimed
            | {
                "id": str(parent_id),
                "name": "Scholars League",
                "event_type": "LEAGUE_GROUP",
                "path": "scholars-league",
                "updated_at": "2026-01-01T09:00:00",
            },
        ],
    }


async def test_only_staff_see_the_staff_events_list(client: httpx.AsyncClient):
    player = await create_account()

    signed_in = await client.get("/admin/events", headers=player.headers)
    signed_out = await client.get("/admin/events")

    assert signed_in.status_code == 403
    assert signed_out.status_code == 401
