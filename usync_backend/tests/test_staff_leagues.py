import asyncio
import uuid
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import Select, select

from app.models.host_data import LeagueParentEvents
from tests.support.accounts import Account, create_staff
from tests.support.audit_log import staff_actions_logged
from tests.support.event_images import DEFAULT_BANNER, IMAGES, uploaded_to_event
from tests.support.fake_supabase import FakeSupabase
from tests.support.league_parents import (
    SCHOLARS_PAGE,
    delete_league_parent,
    edit_league_parent,
    new_league_parent,
)
from tests.support.listings import AUTUMN_LEAGUE_PAGE, create_league_parent
from tests.support.locks import requests_waiting, rows_held
from tests.support.responses import assert_refused_for, json_list, json_object
from tests.support.staff_listings import BY_HAND, STAFF_LAN, STAFF_LEAGUE, post_listing
from tests.support.whole_events import DAY, HONOLULU, KIRITIMATI

# uSync staff posting a league. What every listing they post has in common is in test_staff_listings,
# and how a league completes is in test_past_events.

EASTERN = "America/New_York"


@pytest.fixture
async def staff() -> Account:
    return await create_staff(can_manage_money=False)


async def posted_league(
    client: httpx.AsyncClient, staff: Account, **fields: object
) -> dict[str, Any]:
    """::param fields any that differ from STAFF_LEAGUE, as the API names them"""

    return json_object(await post_listing(client, staff, STAFF_LEAGUE | fields), 201)


async def league_page(client: httpx.AsyncClient) -> dict[str, Any]:
    return json_object(await client.get(AUTUMN_LEAGUE_PAGE))


async def assert_not_posted(client: httpx.AsyncClient) -> None:
    assert (await client.get(AUTUMN_LEAGUE_PAGE)).status_code == 404


async def test_a_league_staff_post_is_listed_right_away(client: httpx.AsyncClient, staff: Account):
    # So the listings are cached without the league.
    assert "autumn-league" not in (await client.get("/sitemap.xml")).text
    assert json_object(await client.get("/events/Halo/verified"))["league_events"] == []

    posted = await posted_league(
        client,
        staff,
        seasons=["fall", "spring", "fall"],
        teamSize="4v4",
        details=["Double elimination playoffs"],
        feeDetails=["Team Fee: $100", "Free for new teams"],
        verified=True,
    )

    assert posted == {"id": posted["id"], "hosting": "listed", "path": "/autumn-league"}
    page = await league_page(client)
    header = page.pop("header_img")
    assert header.startswith("https://")
    assert page == {
        "event_id": posted["id"],
        "name": "Autumn League",
        "seasonality": "Annual Spring and Fall Seasons",
        "seasons": ["spring", "fall"],
        "season_text": None,
        "start_date": None,
        "end_date": None,
        "timezone": None,
        "details": ["Double elimination playoffs"],
        "region": "North America",
        "team_size": "4v4",
        "fee_details": ["Team Fee: $100", "Free for new teams"],
        "url": "https://example.gg/friday-cup",
        "banner_img": DEFAULT_BANNER,
        "header_img_is_default": True,
        "verified": True,
        "stage": "upcoming",
        "path": "/autumn-league",
        "group": None,
        "is_hs": False,
        "is_college": False,
        "game": "Halo",
        "seo_title": "Autumn League - Halo",
        "seo_description": "4v4 Halo league. Double elimination playoffs.",
    }
    listed = page | {"header_img": header}
    assert json_list(await client.get("/events/leagues/Halo")) == [listed]
    assert json_object(await client.get("/events/Halo/verified"))["league_events"] == [listed]
    assert "autumn-league" in (await client.get("/sitemap.xml")).text


async def test_a_description_is_shown_without_detail_bullets(
    client: httpx.AsyncClient, staff: Account
):
    await posted_league(client, staff, description="Weekly matches.\nPlayoffs in May.")

    page = await league_page(client)
    assert page["details"] == ["Weekly matches.", "Playoffs in May."]
    assert page["seo_description"] == "Halo league. Weekly matches. Playoffs in May."


@pytest.mark.parametrize(
    ("league_type", "is_hs", "is_college"),
    [("standard", False, False), ("high_school", True, False), ("collegiate", False, True)],
)
async def test_a_league_has_one_league_type(
    client: httpx.AsyncClient, staff: Account, league_type: str, is_hs: bool, is_college: bool
):
    await posted_league(client, staff, leagueType=league_type)

    page = await league_page(client)
    assert (page["is_hs"], page["is_college"]) == (is_hs, is_college)


@pytest.mark.parametrize(
    ("sent", "shown"),
    [({}, ""), ({"teamSize": "10v10"}, "10v10"), ({"teamSize": " 1v1 - 5v5 "}, "1v1 - 5v5")],
    ids=["none", "one number", "more than one"],
)
async def test_a_leagues_team_size_can_be_anything(
    client: httpx.AsyncClient, staff: Account, sent: dict[str, str], shown: str
):
    await posted_league(client, staff, **sent)

    assert (await league_page(client))["team_size"] == shown


# ---- dates -----------------------------------------------------------------------------


@pytest.mark.parametrize("seasons", [[], ["spring", "summer"]], ids=["once", "seasonal"])
@pytest.mark.parametrize("timezone", [None, KIRITIMATI])
@pytest.mark.parametrize(
    ("end_date", "dates"),
    [(None, "March 1, 2030"), ("2030-05-31", "March 1 - May 31, 2030")],
    ids=["start only", "both"],
)
async def test_a_leagues_dates_are_days_in_its_timezone(
    client: httpx.AsyncClient,
    staff: Account,
    seasons: list[str],
    timezone: str | None,
    end_date: str | None,
    dates: str,
):
    await posted_league(
        client, staff, seasons=seasons, startDate="2030-03-01", endDate=end_date, timezone=timezone
    )

    page = await league_page(client)
    assert (page["start_date"], page["end_date"], page["timezone"]) == (
        "2030-03-01",
        end_date,
        timezone or EASTERN,
    )
    assert page["seasons"] == seasons
    assert page["seo_description"].startswith("Halo league, March 1")
    assert page["seasonality"] == ("Annual Spring and Summer Seasons" if seasons else dates)


@pytest.mark.parametrize("timezone", [None, HONOLULU, KIRITIMATI])
@pytest.mark.parametrize(
    ("starts_in", "ends_in", "refusal"),
    [
        (-1, None, None),
        (
            -2,
            None,
            {
                "startDate": "This league is already over. If it isn't, add its last day or its"
                " seasons."
            },
        ),
        (-9, 0, None),
        (-9, -1, {"endDate": "This league is already over."}),
    ],
    ids=["second day", "third day", "last day", "after its last day"],
)
async def test_a_league_can_be_posted_until_its_over_unless_it_has_seasons(
    client: httpx.AsyncClient,
    staff: Account,
    timezone: str | None,
    starts_in: int,
    ends_in: int | None,
    refusal: dict[str, str] | None,
):
    """Days are from today where the league is, which is Eastern unless it says otherwise."""

    today = datetime.now(ZoneInfo(timezone or EASTERN)).date()
    dates = {
        "startDate": str(today + starts_in * DAY),
        "endDate": None if ends_in is None else str(today + ends_in * DAY),
        "timezone": timezone,
    }

    once = await post_listing(client, staff, STAFF_LEAGUE | dates | {"seasons": None})
    if refusal is None:
        json_object(once, 201)
        assert (await league_page(client))["stage"] == "underway"
        return
    assert_refused_for(once, refusal)
    await posted_league(client, staff, **dates)
    page = await league_page(client)
    assert (page["stage"], page["start_date"]) == ("upcoming", None)


# ---- what's refused --------------------------------------------------------------------


async def test_every_missing_field_is_reported_at_once(client: httpx.AsyncClient, staff: Account):
    # A LAN could do without the bullet, as it has an entry fee.
    form = {"eventType": "league", "entryFeeCents": 2_500, "region": " "}

    assert_refused_for(
        await post_listing(client, staff, form),
        {
            "name": "Give the event a name.",
            "game": "Pick one of the supported games.",
            "externalUrl": "Add the link to where the event is run.",
            "region": "Add where the league's players can be from, such as North America.",
            "leagueType": "Pick a league type.",
            "feeDetails": "Add at least one fee bullet.",
            "seasons": "Pick the seasons the league runs in, or add its start date.",
        },
    )


async def test_every_wrong_field_is_reported_at_once(client: httpx.AsyncClient, staff: Account):
    await posted_league(client, staff)

    refused = await post_listing(
        client,
        staff,
        STAFF_LEAGUE
        | {
            "name": "AUTUMN league",
            "teamSize": "4v5",
            "leagueType": "college",
            "startsAt": "2030-01-05T03:00:00Z",
            "endDate": "2030-01-05",
            "regions": ["NA"],
            "address": "400 N High St",
            "leagueParent": str(uuid.uuid4()),
        },
    )

    assert_refused_for(
        refused,
        {
            "teamSize": "Both sides need the same team size.",
            "leagueType": "The league type you entered can't be used. Enter it again.",
            "startsAt": "A league has no start time. Give its startDate instead.",
            "startDate": "Add the league's start date, or leave out its last day.",
            "regions": "A league has no regions. Leave it out.",
            "address": "A league has no address. Leave it out.",
            "leagueParent": "There's no league parent with this id.",
            "allowDuplicate": '"Autumn League" is already listed, at /autumn-league. If this is a'
            " different event, confirm that the duplicate is intended.",
        },
    )


async def test_a_league_cant_end_before_it_starts(client: httpx.AsyncClient, staff: Account):
    dates = {"startDate": "2030-03-02", "endDate": "2030-03-01"}

    refused = await post_listing(client, staff, STAFF_LEAGUE | dates)

    assert_refused_for(refused, {"endDate": "The league can't end before the day it starts."})
    await posted_league(client, staff, **dates | {"endDate": "2030-03-02"})


async def test_free_season_text_is_refused(client: httpx.AsyncClient, staff: Account):
    as_seasons = await post_listing(client, staff, STAFF_LEAGUE | {"seasons": ["Annual Fall"]})

    assert_refused_for(
        as_seasons, {"seasons": "The seasons you entered can't be used. Enter it again."}
    )
    for key in ("seasonality", "seasonText"):
        unknown = await post_listing(client, staff, STAFF_LEAGUE | {key: "Annual Fall Season"})
        assert unknown.status_code == 422
        assert key in unknown.text
    await assert_not_posted(client)


async def test_a_lan_cant_have_what_only_a_league_has(client: httpx.AsyncClient, staff: Account):
    only_a_leagues = {
        "seasons": ["fall"],
        "startDate": "2030-01-05",
        "region": "Ohio",
        "leagueType": "standard",
        "leagueParent": str(uuid.uuid4()),
    }

    refused = await post_listing(
        client, staff, STAFF_LAN | BY_HAND | only_a_leagues | {"teamSize": "1v1 - 5v5"}
    )

    assert_refused_for(
        refused,
        {
            "teamSize": "Give one team size, such as 4v4.",
            "seasons": "A LAN has no seasons. Leave it out.",
            "startDate": "A LAN has no start date. Leave it out.",
            "region": "A LAN has no region. Leave it out.",
            "leagueType": "A LAN has no league type. Leave it out.",
            "leagueParent": "A LAN has no league parent. Leave it out.",
        },
    )


async def test_a_duplicate_is_only_posted_if_its_intended(
    client: httpx.AsyncClient, staff: Account
):
    json_object(
        await post_listing(client, staff, STAFF_LAN | BY_HAND | {"name": "Autumn League"}), 201
    )
    # Between seasons, so it's still listed though its dates are over.
    await posted_league(client, staff, startDate="2020-01-01")

    refused = await post_listing(client, staff, STAFF_LEAGUE)
    intended = await posted_league(client, staff, allowDuplicate=True)

    [problem] = json_object(refused, 422)["errors"]
    assert problem["field"] == "allowDuplicate"
    assert intended["path"].startswith("/autumn-league-")


# ---- divisions -------------------------------------------------------------------------


async def test_a_division_shows_under_its_league_parent(client: httpx.AsyncClient, staff: Account):
    parent = await new_league_parent(client, staff)

    division = await posted_league(client, staff, leagueParent=parent["id"])

    page = await league_page(client)
    assert (page["event_id"], page["group"]) == (division["id"], "Scholars League")
    assert json_object(await client.get(SCHOLARS_PAGE))["leagues"] == [page]
    [listed] = json_list(await client.get("/events/leagues/Halo"))
    assert (listed["name"], listed["leagues"]) == ("Scholars League", [page])


async def test_a_division_has_the_same_game_as_its_league_parent(
    client: httpx.AsyncClient, staff: Account
):
    parent = await new_league_parent(client, staff, game="valorant")

    refused = await post_listing(client, staff, STAFF_LEAGUE | {"leagueParent": parent["id"]})

    assert_refused_for(
        refused,
        {
            "leagueParent": '"Scholars League" is a Valorant league parent, so its divisions have'
            " to be Valorant leagues too."
        },
    )
    await assert_not_posted(client)


@pytest.mark.parametrize("slash", ["", "/"])
async def test_a_leagues_url_avoids_its_games_league_parents(
    client: httpx.AsyncClient, staff: Account, slash: str
):
    await create_league_parent(name="Other", game="Halo", path=f"{slash}autumn-league")

    posted = await posted_league(client, staff)

    assert posted["path"].startswith("/autumn-league-")
    page = json_object(await client.get(f"/events/leagues/Halo{posted['path']}/information"))
    assert page["event_id"] == posted["id"]


async def test_a_division_joins_a_league_parent_being_renamed(
    client: httpx.AsyncClient, staff: Account
):
    parent = await new_league_parent(client, staff)

    async with rows_held(parent_row(parent)):
        rename = asyncio.create_task(
            edit_league_parent(client, staff, parent["id"], name="Academy League")
        )
        await requests_waiting(1)
        post = asyncio.create_task(posted_league(client, staff, leagueParent=parent["id"]))
        await requests_waiting(2)
    json_object(await rename)
    await post

    assert (await league_page(client))["group"] == "Academy League"


async def test_a_division_cant_join_a_league_parent_being_deleted(
    client: httpx.AsyncClient, staff: Account
):
    parent = await new_league_parent(client, staff)

    async with rows_held(parent_row(parent)):
        deletion = asyncio.create_task(delete_league_parent(client, staff, parent["id"]))
        await requests_waiting(1)
        post = asyncio.create_task(
            post_listing(client, staff, STAFF_LEAGUE | {"leagueParent": parent["id"]})
        )
        await requests_waiting(2)

    assert (await deletion).is_success
    assert_refused_for(await post, {"leagueParent": "There's no league parent with this id."})


def parent_row(parent: dict[str, Any]) -> Select[tuple[LeagueParentEvents]]:
    return select(LeagueParentEvents).where(LeagueParentEvents.id == uuid.UUID(parent["id"]))


# ---- afterwards ------------------------------------------------------------------------


async def test_a_post_is_in_the_audit_log(client: httpx.AsyncClient, staff: Account):
    posted = await posted_league(client, staff)

    assert await staff_actions_logged("event_post") == [
        (
            staff.email,
            {"event_id": posted["id"], "event_name": "Autumn League", "path": "/autumn-league"},
        )
    ]


async def test_staff_upload_a_leagues_images(
    client: httpx.AsyncClient, staff: Account, storage: FakeSupabase
):
    posted = await posted_league(client, staff, verified=True)

    uploads = [await uploaded_to_event(client, staff, posted["id"], image) for image in IMAGES]

    page = await league_page(client)
    assert [page["banner_img"], page["header_img"]] == uploads
