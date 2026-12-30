import uuid
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import update

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.host_data import Events
from app.services.sweeper import sweep_once
from tests.support.accounts import create_account, create_staff
from tests.support.completed_events import complete_event
from tests.support.event_drafts import LISTED_TOURNAMENT, publish_draft, published, start_draft
from tests.support.hosted_events import (
    HostedEvent,
    add_entries,
    award,
    create_event,
    decisions,
    event_page,
    live_event,
    ready_matches,
    revert_decision,
    rule,
)
from tests.support.information_pages import TOURNAMENT_PAGE
from tests.support.listings import create_league, create_league_parent
from tests.support.passes import Lan, add_tier, create_lan
from tests.support.responses import json_list, json_object
from tests.support.whole_events import HONOLULU, KIRITIMATI, cancel, delete

# Listed events move through their stages by themselves, and Past and Cancelled Events leave the
# listings. Time passes by dating events around the real now (ADR backend-0006).

HOUR, DAY = timedelta(hours=1), timedelta(days=1)


async def list_lan(
    starts_in: timedelta, last_day: date | None = None, *, timezone: str = HONOLULU, **fields: Any
) -> Lan:
    """A verified Halo LAN starting this long from now, lasting one day unless given a last one."""

    starts_at = (clock.now() + starts_in).astimezone(ZoneInfo(timezone))
    return await create_lan(
        first_day=starts_at.date(),
        last_day=last_day,
        start_time=starts_at.time(),
        timezone=timezone,
        verified=True,
        **fields,
    )


async def listed_lan_ids(client: httpx.AsyncClient) -> set[str]:
    """The LANs on their game's page, once every other listing of LANs is found to have the same."""

    by_game = json_list(await client.get("/events/lans/Halo"))
    everywhere = json_list(await client.get("/events/all_lans"))
    verified_by_game = json_object(await client.get("/events/Halo/verified"))["lan_events"]
    verified_by_type = json_object(await client.get("/events/lans/verified/event/type"))[
        "lan_events"
    ]
    ids = {lan["event_id"] for lan in by_game}
    for listing in (everywhere, verified_by_game, verified_by_type):
        assert {lan["event_id"] for lan in listing} == ids
    return ids


async def lan_page(client: httpx.AsyncClient, lan: Lan) -> dict[str, Any]:
    return json_object(await client.get(f"/events/lans/{lan.slug}/information"))


async def test_a_lan_is_listed_until_midnight_after_its_last_day_at_the_venue(
    client: httpx.AsyncClient,
):
    last_day = datetime.now(ZoneInfo(HONOLULU)).date()
    still_on = await list_lan(-3 * DAY, last_day, timezone=HONOLULU)
    over = await list_lan(-3 * DAY, last_day, timezone=KIRITIMATI)

    assert await listed_lan_ids(client) == {str(still_on.event_id)}
    pages = [await lan_page(client, lan) for lan in (still_on, over)]
    assert [(page["stage"], page["archived"]) for page in pages] == [
        ("underway", False),
        ("complete", True),
    ]


@pytest.mark.parametrize(
    ("starts_in", "days_left", "stage"),
    [
        (HOUR, 0, "upcoming"),
        (-HOUR, 0, "underway"),
        (-HOUR, 1, "underway"),
        (-3 * DAY, -1, "complete"),
    ],
    ids=["before its start", "on its last day", "before its last day", "after its last day"],
)
async def test_a_lans_page_says_its_stage(
    client: httpx.AsyncClient, starts_in: timedelta, days_left: int, stage: str
):
    # 12 hours apart, so in one of them an hour either way is the same day.
    timezone = next(
        zone for zone in ("UTC", "Etc/GMT-12") if 2 <= datetime.now(ZoneInfo(zone)).hour < 22
    )
    last_day = datetime.now(ZoneInfo(timezone)).date() + days_left * DAY
    lan = await list_lan(starts_in, last_day, timezone=timezone)

    assert (await lan_page(client, lan))["stage"] == stage


async def test_a_cancelled_lan_leaves_the_listings_but_keeps_its_page(client: httpx.AsyncClient):
    before_start = await list_lan(DAY, cancelled_at=clock.now())
    # Cancelled for good: its last day passing doesn't complete it.
    long_over = await list_lan(-9 * DAY, cancelled_at=clock.now() - 10 * DAY)

    assert await listed_lan_ids(client) == set()
    for lan in (before_start, long_over):
        page = await lan_page(client, lan)
        assert (page["stage"], page["archived"]) == ("cancelled", False)


async def test_a_stored_archived_value_changes_nothing(client: httpx.AsyncClient):
    upcoming = await list_lan(DAY, archived=True)
    over = await list_lan(-3 * DAY, archived=False)

    assert await listed_lan_ids(client) == {str(upcoming.event_id)}
    assert (await lan_page(client, upcoming))["archived"] is False
    assert (await lan_page(client, over))["archived"] is True


# ---- leagues and tournaments ---------------------------------------------------------


async def list_league(name: str, **facts: Any) -> str:
    """
    A verified Halo league, whose page is /{name}. It has old season text unless given a start time
    or seasons. Returns its event id.
    """

    seasons = {} if "starts_at" in facts or "seasons" in facts else {"seasonality": "Fall"}
    league: dict[str, Any] = {
        "name": name,
        "path": f"/{name}",
        "game": "Halo",
        "url": "https://ladder.example.com",
        "region": "NA",
        "team_size": "4v4",
        "verified": True,
    }
    return str(await create_league(**league | seasons | facts))


async def listed_league_ids(client: httpx.AsyncClient) -> set[str]:
    """The leagues on their game's page, once the verified lists are found to have the same."""

    by_game = json_list(await client.get("/events/leagues/Halo"))
    verified_by_game = json_object(await client.get("/events/Halo/verified"))["league_events"]
    verified_by_type = json_object(await client.get("/events/leagues/verified/event/type"))[
        "league_events"
    ]
    ids = {league["event_id"] for league in by_game}
    for listing in (verified_by_game, verified_by_type):
        assert {league["event_id"] for league in listing} == ids
    return ids


async def league_page(client: httpx.AsyncClient, name: str) -> dict[str, Any]:
    return json_object(await client.get(f"/events/leagues/Halo/{name}/information"))


async def test_leagues_are_listed_until_they_complete_or_are_cancelled(client: httpx.AsyncClient):
    now = clock.now()
    upcoming = await list_league("upcoming", starts_at=now + HOUR)
    started = await list_league("started", starts_at=now - HOUR)
    await list_league("long-started", starts_at=now - 3 * DAY)
    underway = await list_league(
        "underway", starts_at=now - 30 * DAY, end_date=(now + 30 * DAY).date(), timezone="UTC"
    )
    await list_league(
        "over", starts_at=now - 30 * DAY, end_date=(now - 2 * DAY).date(), timezone="UTC"
    )
    no_start = await list_league("no-start")
    never_starts = await list_league("never-starts", end_date=(now - 2 * DAY).date())
    await list_league("cancelled", starts_at=now + DAY, cancelled_at=now)

    assert await listed_league_ids(client) == {
        upcoming,
        started,
        underway,
        no_start,
        never_starts,
    }
    stages = {
        name: (await league_page(client, name))["stage"]
        for name in (
            "upcoming",
            "started",
            "long-started",
            "underway",
            "over",
            "no-start",
            "cancelled",
        )
    }
    assert stages == {
        "upcoming": "upcoming",
        "started": "underway",
        "long-started": "complete",
        "underway": "underway",
        "over": "complete",
        "no-start": "upcoming",
        "cancelled": "cancelled",
    }


@pytest.mark.parametrize("timezone", [None, HONOLULU, KIRITIMATI])
@pytest.mark.parametrize(
    ("starts_in", "ends_in", "stage"),
    [
        (1, None, "upcoming"),
        (0, None, "underway"),
        (-1, None, "underway"),
        (-2, None, "complete"),
        (1, 1, "upcoming"),
        (-9, 0, "underway"),
        (-9, -1, "complete"),
        # A last day right after the start isn't stretched to the day after.
        (-1, -1, "complete"),
    ],
)
async def test_a_league_completes_after_its_last_day_unless_it_has_seasons(
    client: httpx.AsyncClient,
    timezone: str | None,
    starts_in: int,
    ends_in: int | None,
    stage: str,
):
    """Days are from today where the league is, which is Eastern unless it says otherwise."""

    zone = ZoneInfo(timezone or "America/New_York")
    today = datetime.now(zone).date()
    start_date = today + starts_in * DAY
    end_date = None if ends_in is None else today + ends_in * DAY
    facts = {
        "starts_at": datetime.combine(start_date, time(), zone),
        "end_date": end_date,
        # The database only takes a last day with a timezone.
        "timezone": timezone or (None if end_date is None else zone.key),
    }
    once = await list_league("once", **facts)
    seasonal = await list_league("seasonal", seasons=["spring", "fall"], **facts)
    old_text = await list_league("old-text", seasonality="Multiple Seasons Annually", **facts)

    over = stage == "complete"
    assert await listed_league_ids(client) == {seasonal, old_text} | (set() if over else {once})
    dates = {
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat() if end_date else None,
        "timezone": zone.key,
    }
    no_dates = dict.fromkeys(dates)
    between_seasons = {"stage": "upcoming"} | no_dates
    for name, shown in (
        ("once", {"stage": stage} | dates),
        ("seasonal", between_seasons if over else {"stage": stage} | dates),
        ("old-text", between_seasons if over else {"stage": stage} | dates),
    ):
        page = await league_page(client, name)
        assert {field: page[field] for field in shown} == shown
        year_shown = str(start_date.year) in page["seo_description"]
        assert year_shown is (shown["start_date"] is not None)


async def test_a_seasonal_league_with_no_start_is_upcoming(client: httpx.AsyncClient):
    league = await list_league("seasonal", seasons=["winter"])

    assert await listed_league_ids(client) == {league}
    assert (await league_page(client, "seasonal"))["stage"] == "upcoming"


async def test_an_owner_deletes_a_seasonal_league_cancelled_between_seasons(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    league = await list_league(
        "seasonal", owner=host, seasons=["fall"], starts_at=clock.now() - 9 * DAY
    )

    for response in (await cancel(client, league, host), await delete(client, league, host)):
        assert response.is_success, response.text

    page = await client.get("/events/leagues/Halo/seasonal/information")
    assert page.status_code == 404


async def test_a_league_parents_page_only_has_divisions_still_in_the_listings(
    client: httpx.AsyncClient,
):
    for parent in ("scholars", "retired"):
        await create_league_parent(name=parent, path=parent, game="Halo")
    current = await list_league("gold", group="scholars")
    await list_league("silver", group="scholars", starts_at=clock.now() - 3 * DAY)
    await list_league("bronze", group="retired", cancelled_at=clock.now())

    [listed] = json_list(await client.get("/events/leagues/Halo"))
    assert [division["event_id"] for division in listed["leagues"]] == [current]
    for parent, divisions in (("scholars", [current]), ("retired", [])):
        page = json_object(await client.get(f"/events/leagues/Halo/{parent}/information"))
        children = json_list(await client.get(f"/events/leagues/Halo/{parent}/children"))
        assert page["name"] == parent
        for shown in (page["leagues"], children):
            assert [division["event_id"] for division in shown] == divisions


async def test_a_listed_tournaments_page_says_its_stage(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_draft(
        client, host, **LISTED_TOURNAMENT | {"hostProfile": host.profile_public_id}
    )
    path = json_object(await publish_draft(client, host, draft_id))["path"]

    async def stage_once(**facts: datetime) -> str:
        async with AsyncSessionLocal.begin() as db:
            await db.execute(update(Events).where(Events.path == path).values(**facts))
        page = json_object(await client.get(f"/events/tournaments{path}/information"))
        return page["stage"]

    assert await stage_once(starts_at=clock.now() + HOUR) == "upcoming"
    assert await stage_once(starts_at=clock.now() - HOUR) == "complete"
    assert await stage_once(cancelled_at=clock.now()) == "cancelled"


@pytest.mark.parametrize("timezone", [HONOLULU, KIRITIMATI])
async def test_a_listed_tournament_is_underway_until_its_last_day_ends(
    client: httpx.AsyncClient, timezone: str
):
    host = await create_account("host")
    form = LISTED_TOURNAMENT | {"endDate": "2030-01-06", "timezone": timezone}
    event_id = await published(client, host, form)
    today = clock.now().astimezone(ZoneInfo(timezone)).date()

    async def stage_with(last_day: date) -> str:
        async with AsyncSessionLocal.begin() as db:
            event = await db.get_one(Events, uuid.UUID(event_id))
            event.starts_at, event.end_date = clock.now() - 3 * DAY, last_day
        page = json_object(await client.get(TOURNAMENT_PAGE))
        return page["stage"]

    assert await stage_with(today) == "underway"
    assert await stage_with(today - DAY) == "complete"


# ---- the sitemap and staff's tabs ----------------------------------------------------


async def test_the_sitemap_keeps_past_events_and_drops_cancelled_ones(client: httpx.AsyncClient):
    now = clock.now()
    await list_lan(-3 * DAY, path="/past-lan")
    await list_lan(DAY, path="/cancelled-lan", cancelled_at=now)
    await list_league("past-league", starts_at=now - 3 * DAY)
    await list_league("cancelled-league", cancelled_at=now)

    sitemap = (await client.get("/sitemap.xml")).text

    shown = {
        path
        for path in ("past-lan", "cancelled-lan", "past-league", "cancelled-league")
        if path in sitemap
    }
    assert shown == {"past-lan", "past-league"}


async def test_staffs_events_tab_drops_past_events_and_shows_cancelled_ones(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    now = clock.now()
    await list_lan(DAY, name="upcoming LAN", archived=True)
    await list_lan(-3 * DAY, name="past LAN")
    await list_lan(-3 * DAY, name="cancelled LAN", cancelled_at=now)
    await list_league("upcoming league")
    await list_league("past league", starts_at=now - 3 * DAY)
    await list_league("cancelled league", starts_at=now - DAY, cancelled_at=now)

    tab = json_object(await client.get("/admin/events", headers=staff.headers))

    assert {event["name"] for event in tab["events"]} == {
        "upcoming LAN",
        "cancelled LAN",
        "upcoming league",
        "cancelled league",
    }


async def test_staffs_passes_tab_drops_past_events_and_cancelled_ones_owing_no_refund(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    for lan in (
        await list_lan(DAY, name="upcoming", archived=True),
        await list_lan(-3 * DAY, name="past"),
        await list_lan(DAY, name="cancelled", cancelled_at=clock.now()),
    ):
        await add_tier(lan)

    tab = json_object(await client.get("/admin/passes/events", headers=staff.headers))

    assert [event["name"] for event in tab["events"]] == ["upcoming"]


# ---- hosted events -------------------------------------------------------------------


async def on_game_page(client: httpx.AsyncClient, event: HostedEvent) -> bool:
    page = json_object(
        await client.get(
            "/brackets/discover", params={"game": "call_of_duty", "type": "tournament"}
        )
    )
    return event.public_id in [listed["id"] for listed in page["events"]]


async def test_a_free_hosted_event_that_reopens_is_back_on_its_games_page(
    client: httpx.AsyncClient,
):
    event, _ = await live_event(client)
    page = await event_page(client, event, event.host)
    while codes := ready_matches(page):
        page = await rule(client, event, codes[0], award("a", best_of=3), event.host)
    assert page["stage"] == "complete"
    assert not await on_game_page(client, event)

    newest, *_ = await decisions(client, event, event.host)
    json_object(await revert_decision(client, event, newest["id"], event.host))

    assert (await event_page(client, event))["stage"] == "live"
    assert await on_game_page(client, event)


async def test_a_prize_event_stays_on_its_games_page_until_its_paid_out(
    client: httpx.AsyncClient,
):
    event = await create_event(guarantee_cents=1_000)
    await complete_event(event, await add_entries(event, 2))
    assert (await event_page(client, event))["stage"] == "complete"
    assert await on_game_page(client, event)

    await sweep_once()

    assert (await event_page(client, event))["stage"] == "paid_out"
    assert not await on_game_page(client, event)
