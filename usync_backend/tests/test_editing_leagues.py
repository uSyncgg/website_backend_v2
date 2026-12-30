import asyncio
import uuid
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import select, update

from app.core.db import AsyncSessionLocal
from app.models.games import Games
from app.models.host_data import Events, LeagueParentEvents
from app.services.event_dates import start_of_day
from tests.support.accounts import Account, create_account, create_staff
from tests.support.audit_log import logged_details, staff_actions_logged
from tests.support.league_parents import (
    delete_league_parent,
    edit_league_parent,
    new_league_parent,
)
from tests.support.listings import (
    AUTUMN_LEAGUE_PAGE,
    autumn_league,
    create_league,
    create_league_parent,
)
from tests.support.locks import requests_waiting, rows_held
from tests.support.notifications import told_of_staff
from tests.support.responses import assert_refused, assert_refused_for, json_list, json_object
from tests.support.staff_listings import (
    edit_listing,
    league_page,
    listing_to_edit,
    posted_league,
)
from tests.support.whole_events import DAY, HONOLULU, KIRITIMATI, staff_cancel

# An event owner and uSync staff changing what only a listed league has. What every listed event has
# in common is in test_editing_listed_events, and posting's rules are in test_staff_leagues.

EASTERN = "America/New_York"
ONLY_STAFF = "Only uSync staff can change this."
NO_TIME = {"seasons": "Pick the seasons the league runs in, or add its start date."}
URL_TAKEN = {"game": "Another league in this game already has this league's URL."}


@pytest.fixture
async def staff() -> Account:
    return await create_staff(can_manage_money=False)


@pytest.fixture
async def owner() -> Account:
    return await create_account("host")


def in_days(days: int, timezone: str = EASTERN) -> date:
    """That many days from today, where the league is."""

    return datetime.now(ZoneInfo(timezone)).date() + days * DAY


async def owned_league(
    owner: Account | None,
    *,
    starts_in: int | None = None,
    ends_in: int | None = None,
    **fields: Any,
) -> str:
    """
    A Halo league at AUTUMN_LEAGUE_PAGE that someone has claimed.

    ::param starts_in its first day, in days from today, and `ends_in` its last. Both are Eastern
    """

    dates: dict[str, object] = {}
    if starts_in is not None:
        dates = {"starts_at": start_of_day(in_days(starts_in), EASTERN), "timezone": EASTERN}
    if ends_in is not None:
        dates["end_date"] = in_days(ends_in)
    league: dict[str, Any] = {
        "name": "Autumn League",
        "path": "/autumn-league",
        "game": "Halo",
        "url": "https://example.com",
        "team_size": "4v4",
        "region": "North America",
        "fee_details": ["Team Fee: $100"],
    }
    return str(await create_league(owner=owner, **league | dates | fields))


async def as_it_is(client: httpx.AsyncClient, event_id: str) -> dict[str, Any]:
    return json_object(await listing_to_edit(client, await create_staff(), event_id))


# ---- what an owner changes ---------------------------------------------------------------


async def test_an_owner_changes_everything_about_their_league(
    client: httpx.AsyncClient, owner: Account
):
    league = await owned_league(owner, seasons=["fall"])
    before = await league_page(client)

    edited = await edit_listing(
        client,
        owner,
        league,
        name="Winter League",
        details=["Swiss"],
        feeDetails=["Team Fee: $50"],
        seasons=["winter", "spring", "winter"],
        startDate="2030-01-05",
        endDate="2030-03-30",
        timezone=KIRITIMATI,
        region="Europe",
        leagueType="collegiate",
        teamSize="1v1 - 5v5",
    )

    assert json_object(edited) == {"id": league, "hosting": "listed", "path": "/autumn-league"}
    assert await league_page(client) == before | {
        "name": "Winter League",
        "details": ["Swiss"],
        "fee_details": ["Team Fee: $50"],
        "seasonality": "Annual Spring and Winter Seasons",
        "seasons": ["spring", "winter"],
        "start_date": "2030-01-05",
        "end_date": "2030-03-30",
        "timezone": KIRITIMATI,
        "region": "Europe",
        "is_college": True,
        "team_size": "1v1 - 5v5",
        "seo_title": "Winter League - Halo",
        "seo_description": "Halo league, January 5 - March 30, 2030. Swiss.",
    }


@pytest.mark.parametrize(
    ("sent", "shown"), [("2v2", "2v2"), ("1v1 - 5v5", "1v1 - 5v5"), (None, "")]
)
@pytest.mark.parametrize("before", ["4v4", "3v3 / 4v4"])
async def test_a_new_team_size_replaces_the_old_one(
    client: httpx.AsyncClient, owner: Account, before: str, sent: str | None, shown: str
):
    league = await owned_league(owner, seasons=["fall"], team_size=before)

    json_object(await edit_listing(client, owner, league, teamSize=sent))

    assert (await league_page(client))["team_size"] == shown


@pytest.mark.parametrize(
    "facts",
    [
        {"seasonality": "Multiple Seasons Annually", "team_size": "3v3 / 4v4"},
        {"seasons": ["winter", "spring"], "is_hs": True},
        {"seasons": ["fall"], "starts_in": -9, "ends_in": -2},
        {"starts_in": -1, "is_college": True},
    ],
    ids=["old text", "seasons", "between seasons", "underway"],
)
async def test_sending_a_league_back_as_it_is_changes_nothing(
    client: httpx.AsyncClient, staff: Account, owner: Account, facts: dict[str, Any]
):
    parent = await new_league_parent(client, staff)
    league = await owned_league(owner, group=parent["name"], **facts)
    before = await as_it_is(client, league)
    assert before["leagueParent"] == parent["id"]
    sent = {
        field: before[field]
        for field in [
            "name",
            "game",
            "teamSize",
            "seasons",
            "startsAt",
            "startDate",
            "endDate",
            "timezone",
            "region",
            "leagueType",
            "leagueParent",
            "feeDetails",
            "externalUrl",
        ]
    }

    for account in (owner, staff):
        json_object(await edit_listing(client, account, league, **sent))

    assert await as_it_is(client, league) == before
    assert await staff_actions_logged("event_edit") == []


async def test_staff_read_what_they_can_edit_of_a_league(client: httpx.AsyncClient, staff: Account):
    parent = await new_league_parent(client, staff)
    posted = await posted_league(
        client,
        staff,
        seasons=["fall", "spring"],
        startDate="2030-03-01",
        timezone=HONOLULU,
        leagueType="high_school",
        leagueParent=parent["id"],
        teamSize="4v4",
    )

    now = await as_it_is(client, posted["id"])

    assert now["eventType"] == "league"
    shown = {
        "seasons": ["spring", "fall"],
        "seasonText": None,
        "startsAt": None,
        "startDate": "2030-03-01",
        "endDate": None,
        "timezone": HONOLULU,
        "region": "North America",
        "leagueType": "high_school",
        "leagueParent": parent["id"],
        "teamSize": "4v4",
    }
    assert {field: now[field] for field in shown} == shown


# ---- what's refused ----------------------------------------------------------------------


async def test_every_problem_with_a_league_is_reported_at_once_and_nothing_changes(
    client: httpx.AsyncClient, owner: Account
):
    league = await owned_league(owner, seasons=["fall"])
    before = await as_it_is(client, league)

    refused = await edit_listing(
        client,
        owner,
        league,
        name="Fine, but not saved",
        seasons=[],
        startsAt="2020-01-05T03:00:00Z",
        endDate="2030-01-05",
        region=" ",
        leagueType=None,
        teamSize="4v5",
        game=None,
        feeDetails=[],
        regions=["NA"],
        leagueParent=str(uuid.uuid4()),
    )

    assert_refused_for(
        refused,
        {
            "startsAt": "A league has no start time. Give its startDate instead.",
            "startDate": "Add the league's start date, or leave out its last day.",
            "region": "Add where the league's players can be from, such as North America.",
            "leagueType": "Pick a league type.",
            "teamSize": "Both sides need the same team size.",
            "game": "Pick one of the supported games.",
            "feeDetails": "Add at least one fee bullet.",
            "regions": "A league has no regions. Leave it out.",
            "leagueParent": ONLY_STAFF,
        },
    )
    assert await as_it_is(client, league) == before


async def test_a_league_cant_end_before_it_starts(client: httpx.AsyncClient, staff: Account):
    league = await owned_league(None, starts_in=5, ends_in=9)
    problem = {"endDate": "The league can't end before the day it starts."}

    for changes in ({"startDate": str(in_days(10))}, {"endDate": str(in_days(4))}):
        assert_refused_for(await edit_listing(client, staff, league, **changes), problem)

    json_object(await edit_listing(client, staff, league, endDate=str(in_days(5))))


async def test_an_older_league_can_be_fixed_without_following_todays_rules(
    client: httpx.AsyncClient, owner: Account
):
    league = await owned_league(owner, seasonality="Fall", region="", fee_details=[])

    json_object(await edit_listing(client, owner, league, name="Autumn Leagues"))

    page = await league_page(client)
    assert (page["name"], page["region"], page["fee_details"]) == ("Autumn Leagues", "", [])


# ---- when it runs ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("facts", "emptied"),
    [
        ({"seasons": ["fall"]}, {"seasons": []}),
        ({"seasons": ["fall"]}, {"seasons": None}),
        ({"starts_in": 5}, {"startDate": None}),
        ({"seasons": ["fall"], "starts_in": 5}, {"seasons": [], "startDate": None}),
    ],
)
async def test_a_league_always_says_when_it_runs(
    client: httpx.AsyncClient,
    staff: Account,
    owner: Account,
    facts: dict[str, Any],
    emptied: dict[str, None | list[str]],
):
    league = await owned_league(owner, **facts)
    before = await as_it_is(client, league)

    for account in (owner, staff):
        assert_refused_for(await edit_listing(client, account, league, **emptied), NO_TIME)

    assert await as_it_is(client, league) == before


@pytest.mark.parametrize(
    ("picked", "shown"),
    [
        ({"seasons": ["fall", "spring"]}, "Annual Spring and Fall Seasons"),
        ({"startDate": "2030-03-01"}, "March 1, 2030"),
    ],
    ids=["seasons", "start date"],
)
async def test_picking_seasons_or_a_start_date_replaces_the_old_season_text(
    client: httpx.AsyncClient, owner: Account, picked: dict[str, Any], shown: str
):
    league = await owned_league(owner, seasonality="Multiple Seasons Annually")

    for other_edit in (
        {"region": "Europe", "teamSize": "2v2", "name": "Autumn Leagues"},
        {"seasons": [], "startDate": None},
        {"timezone": HONOLULU},
    ):
        json_object(await edit_listing(client, owner, league, **other_edit))
        page = await league_page(client)
        assert page["season_text"] == page["seasonality"] == "Multiple Seasons Annually"
    json_object(await edit_listing(client, owner, league, **picked))

    page = await league_page(client)
    assert (page["season_text"], page["seasonality"]) == (None, shown)
    assert (await as_it_is(client, league))["seasonText"] is None


@pytest.mark.parametrize("by_staff", [True, False])
async def test_a_league_without_its_seasons_completes_by_its_dates(
    client: httpx.AsyncClient, staff: Account, owner: Account, by_staff: bool
):
    league = await owned_league(owner, seasons=["fall"], starts_in=-9, ends_in=-2)
    assert (await league_page(client))["stage"] == "upcoming"

    json_object(await edit_listing(client, staff if by_staff else owner, league, seasons=[]))

    page = await league_page(client)
    assert (page["stage"], page["start_date"], page["end_date"]) == (
        "complete",
        str(in_days(-9)),
        str(in_days(-2)),
    )
    assert json_list(await client.get("/events/leagues/Halo")) == []
    assert_refused(
        await edit_listing(client, owner, league, seasons=["fall"]),
        409,
        "This event is over, so it can't be changed.",
    )
    json_object(await edit_listing(client, staff, league, seasons=["fall"]))
    assert (await league_page(client))["stage"] == "upcoming"


# ---- the next season ---------------------------------------------------------------------


@pytest.mark.parametrize("ends_in", [None, -2])
@pytest.mark.parametrize("next_end", [None, 40])
async def test_an_owner_sets_the_next_seasons_dates_once_the_last_is_over(
    client: httpx.AsyncClient, owner: Account, ends_in: int | None, next_end: int | None
):
    league = await owned_league(owner, seasons=["fall"], starts_in=-9, ends_in=ends_in)
    dates = {"startDate": str(in_days(5))}
    if next_end is not None:
        dates["endDate"] = str(in_days(next_end))

    json_object(await edit_listing(client, owner, league, **dates))

    page = await league_page(client)
    assert (page["stage"], page["start_date"], page["end_date"], page["timezone"]) == (
        "upcoming",
        str(in_days(5)),
        dates.get("endDate"),
        EASTERN,
    )


async def test_an_owner_changes_the_timezone_between_seasons(
    client: httpx.AsyncClient, owner: Account
):
    league = await owned_league(owner, seasons=["fall"], starts_in=-9, ends_in=-3)

    json_object(await edit_listing(client, owner, league, timezone=HONOLULU))

    now = await as_it_is(client, league)
    assert (now["startDate"], now["timezone"], now["stage"]) == (
        str(in_days(-9)),
        HONOLULU,
        "upcoming",
    )


# Eastern's last season ended 2 days ago. Kiritimati's ended yesterday, which is Honolulu's today.
ENDED_IN_KIRITIMATI = {
    "starts_at": start_of_day(in_days(-9), KIRITIMATI),
    "timezone": KIRITIMATI,
    "end_date": in_days(0, HONOLULU),
}
# Without a last day, it ended with the day after its start.
STARTED_ONLY_IN_KIRITIMATI = {
    "starts_at": start_of_day(in_days(-1, HONOLULU), KIRITIMATI),
    "timezone": KIRITIMATI,
}


@pytest.mark.parametrize(
    ("last_season", "changes"),
    [
        ({"starts_in": -9, "ends_in": -2}, {"endDate": str(in_days(5))}),
        ({"starts_in": -9, "ends_in": -2}, {"endDate": str(in_days(0))}),
        ({"starts_in": -9}, {"endDate": str(in_days(5)), "startDate": str(in_days(-9))}),
        ({"starts_in": -9, "ends_in": -2}, {"endDate": str(in_days(5)), "seasons": []}),
        (ENDED_IN_KIRITIMATI, {"timezone": HONOLULU}),
        (STARTED_ONLY_IN_KIRITIMATI, {"timezone": HONOLULU}),
    ],
    ids=[
        "later end",
        "ends today",
        "same start sent",
        "no seasons",
        "timezone",
        "timezone, start only",
    ],
)
async def test_an_owner_cant_bring_the_last_seasons_start_back(
    client: httpx.AsyncClient,
    staff: Account,
    owner: Account,
    last_season: dict[str, Any],
    changes: dict[str, Any],
):
    """They couldn't move the start of a league that's underway, so they'd be stuck with it."""

    league = await owned_league(owner, seasons=["fall"], **last_season)
    before = await as_it_is(client, league)
    assert before["stage"] == "upcoming"

    refused = await edit_listing(client, owner, league, **changes)

    assert_refused_for(
        refused,
        {
            "startDate": "This would bring last season's start back. Add the next season's start"
            " date too."
        },
    )
    assert await as_it_is(client, league) == before
    json_object(await edit_listing(client, staff, league, **changes))
    assert (await as_it_is(client, league))["stage"] == "underway"


async def test_a_last_seasons_dates_can_be_corrected_or_cleared(
    client: httpx.AsyncClient, staff: Account
):
    league = await owned_league(None, seasons=["fall"], starts_in=-9, ends_in=-2)

    json_object(await edit_listing(client, staff, league, startDate=str(in_days(-8))))
    now = await as_it_is(client, league)
    assert (now["startDate"], now["endDate"]) == (str(in_days(-8)), str(in_days(-2)))
    json_object(await edit_listing(client, staff, league, startDate=None))

    now = await as_it_is(client, league)
    assert (now["startDate"], now["endDate"], now["stage"]) == (None, None, "upcoming")


@pytest.mark.parametrize("timezone", [HONOLULU, KIRITIMATI])
async def test_an_owners_next_season_can_start_today_but_not_before(
    client: httpx.AsyncClient, owner: Account, timezone: str
):
    """A league starts on a day, so today is only over once the day is, where the league is."""

    league = await owned_league(owner, seasons=["fall"], starts_in=-9)

    refused = await edit_listing(
        client, owner, league, startDate=str(in_days(-1, timezone)), timezone=timezone
    )
    assert_refused_for(
        refused, {"startDate": "This start date has already passed. Pick a later one."}
    )
    today = str(in_days(0, timezone))
    json_object(await edit_listing(client, owner, league, startDate=today, timezone=timezone))

    page = await league_page(client)
    assert (page["stage"], page["start_date"]) == ("underway", today)


@pytest.mark.parametrize(
    "changes",
    [{"startDate": str(in_days(5))}, {"startDate": None}, {"timezone": KIRITIMATI}],
    ids=["later", "none", "timezone"],
)
async def test_an_owner_cant_move_the_start_of_a_season_thats_underway(
    client: httpx.AsyncClient, staff: Account, owner: Account, changes: dict[str, str | None]
):
    league = await owned_league(owner, seasons=["fall"], starts_in=-9, ends_in=3)
    before = await as_it_is(client, league)

    refused = await edit_listing(client, owner, league, **changes, endDate=None)

    assert_refused(
        refused,
        409,
        "This event has started, so only uSync can move its start. Contact uSync support.",
    )
    assert await as_it_is(client, league) == before
    json_object(await edit_listing(client, owner, league, endDate=str(in_days(4))))
    json_object(await edit_listing(client, staff, league, **changes, endDate=None))
    now = await as_it_is(client, league)
    assert {field: now[field] for field in changes} == changes


# ---- its League Parent -------------------------------------------------------------------


async def test_only_staff_move_a_league_between_league_parents(
    client: httpx.AsyncClient, staff: Account, owner: Account
):
    scholars = await new_league_parent(client, staff)
    academy = await new_league_parent(client, staff, name="Academy League")
    league = await owned_league(owner, seasons=["fall"])

    for parent, name in ((scholars, "Scholars League"), (academy, "Academy League")):
        refused = await edit_listing(client, owner, league, leagueParent=parent["id"])
        assert_refused_for(refused, {"leagueParent": ONLY_STAFF})
        json_object(await edit_listing(client, staff, league, leagueParent=parent["id"]))
        assert (await league_page(client))["group"] == name
    out = await edit_listing(client, owner, league, leagueParent=None)
    assert_refused_for(out, {"leagueParent": ONLY_STAFF})
    json_object(await edit_listing(client, staff, league, leagueParent=None))

    assert (await league_page(client))["group"] is None
    unknown = await edit_listing(client, staff, league, leagueParent=str(uuid.uuid4()))
    assert_refused_for(unknown, {"leagueParent": "There's no league parent with this id."})


async def test_a_leagues_game_has_to_match_its_league_parents(
    client: httpx.AsyncClient, staff: Account, owner: Account
):
    halo = await new_league_parent(client, staff)
    valorant = await new_league_parent(client, staff, name="Valorant League", game="valorant")
    league = await owned_league(owner, seasons=["fall"], group="Scholars League")

    into_another = await edit_listing(client, staff, league, leagueParent=valorant["id"])
    assert_refused_for(
        into_another,
        {
            "leagueParent": '"Valorant League" is a Valorant league parent, so its divisions have'
            " to be Valorant leagues too."
        },
    )
    for account in (owner, staff):
        game_alone = await edit_listing(client, account, league, game="valorant")
        assert_refused_for(
            game_alone,
            {
                "game": '"Scholars League" is a Halo league parent, so its divisions have to be'
                " Halo leagues too."
            },
        )
    json_object(
        await edit_listing(client, staff, league, game="valorant", leagueParent=valorant["id"])
    )

    now = await as_it_is(client, league)
    assert (now["game"], now["leagueParent"]) == ("valorant", valorant["id"])
    json_object(await edit_listing(client, staff, league, game="halo", leagueParent=None))
    now = await as_it_is(client, league)
    assert (now["game"], now["leagueParent"]) == ("halo", None)
    assert (await delete_league_parent(client, staff, halo["id"])).is_success


@pytest.mark.parametrize("moves", ["waits for a rename", "waits for a deletion"])
async def test_a_league_moves_into_a_league_parent_thats_changing(
    client: httpx.AsyncClient, staff: Account, moves: str
):
    parent = await new_league_parent(client, staff)
    league = await owned_league(None, seasons=["fall"])
    row = select(LeagueParentEvents).where(LeagueParentEvents.id == uuid.UUID(parent["id"]))

    async with rows_held(row):
        change = asyncio.create_task(
            edit_league_parent(client, staff, parent["id"], name="Academy League")
            if moves == "waits for a rename"
            else delete_league_parent(client, staff, parent["id"])
        )
        await requests_waiting(1)
        edit = asyncio.create_task(edit_listing(client, staff, league, leagueParent=parent["id"]))
        await requests_waiting(2)

    assert (await change).is_success
    if moves == "waits for a rename":
        json_object(await edit)
        assert (await league_page(client))["group"] == "Academy League"
    else:
        assert_refused_for(await edit, {"leagueParent": "There's no league parent with this id."})


# ---- its URL -----------------------------------------------------------------------------


async def test_a_league_cant_move_to_a_game_where_its_url_is_taken(
    client: httpx.AsyncClient, staff: Account, owner: Account
):
    league = await owned_league(owner, seasons=["fall"])
    await owned_league(None, game="Valorant", seasonality="Fall")

    for account in (owner, staff):
        assert_refused_for(await edit_listing(client, account, league, game="valorant"), URL_TAKEN)

    json_object(await edit_listing(client, owner, league, game="rocket_league"))
    assert (await client.get(AUTUMN_LEAGUE_PAGE)).status_code == 404
    moved = await client.get("/events/leagues/Rocket League/autumn-league/information")
    assert json_object(moved)["event_id"] == league


@pytest.mark.parametrize("slash", ["", "/"])
async def test_a_league_cant_move_to_a_league_parent_with_its_url(
    client: httpx.AsyncClient, staff: Account, slash: str
):
    parent = await create_league_parent(
        name="Autumn League", game="Valorant", path=f"{slash}autumn-league"
    )
    league = await owned_league(None, seasons=["fall"])

    refused = await edit_listing(client, staff, league, game="valorant", leagueParent=str(parent))

    assert_refused_for(refused, URL_TAKEN)
    assert (await league_page(client))["group"] is None


async def test_a_url_taken_while_a_league_moves_is_refused(
    client: httpx.AsyncClient, staff: Account
):
    league = await owned_league(None, seasons=["fall"])
    other = await owned_league(None, game="Rocket League", seasonality="Fall")

    async with AsyncSessionLocal.begin() as db:
        valorant = (await db.scalars(select(Games.id).where(Games.key == "valorant"))).one()
        await db.execute(
            update(Events).where(Events.id == uuid.UUID(other)).values(game_id=valorant)
        )
        edit = asyncio.create_task(
            edit_listing(client, staff, league, game="valorant", region="Europe")
        )
        await requests_waiting(1)

    assert_refused_for(await edit, URL_TAKEN)
    assert (await league_page(client))["region"] == "North America"


# ---- stages, and what a staff change leaves behind ---------------------------------------


async def test_only_staff_edit_a_league_thats_over_and_nobody_a_cancelled_one(
    client: httpx.AsyncClient, staff: Account, owner: Account
):
    league = await owned_league(owner, starts_in=-9)

    refused = await edit_listing(client, owner, league, region="Europe")
    assert_refused(refused, 409, "This event is over, so it can't be changed.")
    json_object(await edit_listing(client, staff, league, region="Europe"))
    assert (await league_page(client))["region"] == "Europe"
    json_object(await staff_cancel(client, league, staff))

    for account in (owner, staff):
        cancelled = await edit_listing(client, account, league, region="Asia")
        assert_refused(cancelled, 409, "This event was cancelled.")


async def test_a_staff_edit_of_a_league_is_logged_and_its_owner_told(
    client: httpx.AsyncClient, staff: Account, owner: Account
):
    parent = await new_league_parent(client, staff)
    league = str(await autumn_league(owner=owner))

    json_object(
        await edit_listing(
            client,
            staff,
            league,
            seasons=["fall", "spring"],
            startDate="2030-03-01",
            leagueType="high_school",
            leagueParent=parent["id"],
        )
    )

    about = {"event_id": league, "event_name": "Autumn League"}
    assert await logged_details("event_edit", staff) == {
        **about,
        "old_seasons": "",
        "new_seasons": "spring; fall",
        "old_season_text": "Fall",
        "new_season_text": None,
        "old_start_date": None,
        "new_start_date": "2030-03-01",
        "old_timezone": None,
        "new_timezone": EASTERN,
        "old_league_type": "standard",
        "new_league_type": "high_school",
        "old_league_parent": None,
        "new_league_parent": parent["id"],
    }
    assert await told_of_staff(client, owner) == [
        about | {"summary": "uSync staff edited Autumn League."}
    ]
