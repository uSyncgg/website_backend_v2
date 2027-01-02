import uuid
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.core import clock
from tests.support.accounts import Account, create_account
from tests.support.event_drafts import LISTED_CONVENTION, LISTED_LAN, LISTED_TOURNAMENT, published
from tests.support.hosted_events import create_event
from tests.support.listings import (
    autumn_league,
    create_head_to_head,
    create_league_parent,
    create_wager,
    make_league_hosted,
)
from tests.support.own_listings import OWN_LISTED, own_listed
from tests.support.passes import create_lan
from tests.support.responses import assert_refused, json_object
from tests.support.whole_events import cancel

# The listed events an account owns, as its Event Dashboard lists them.

DAY = timedelta(days=1)
EVENT_ID = uuid.uuid5(uuid.NAMESPACE_URL, "event")


async def own_listed_names(
    client: httpx.AsyncClient, account: Account, *, page_size: int = 50, only: str | None = None
) -> list[str]:
    events = await own_listed(client, account, page_size=page_size, only=only)
    return [event["name"] for event in events]


@pytest.mark.parametrize(
    ("form", "shown"),
    [
        (
            LISTED_LAN,
            {
                "eventType": "lan",
                "game": "Halo",
                "endDate": "2030-01-06",
                "timezone": "America/New_York",
                "canConvert": True,
            },
        ),
        (
            LISTED_CONVENTION,
            {
                "eventType": "convention",
                "game": None,
                "endDate": "2030-01-06",
                "timezone": "America/New_York",
                "canConvert": False,
            },
        ),
        (
            LISTED_TOURNAMENT | {"timezone": "America/Chicago", "endDate": "2030-01-05"},
            {
                "eventType": "tournament",
                "game": "Call of Duty",
                "endDate": "2030-01-05",
                "timezone": "America/Chicago",
                "canConvert": True,
            },
        ),
    ],
    ids=["LAN", "convention", "tournament"],
)
async def test_a_host_finds_the_listed_event_they_posted(
    client: httpx.AsyncClient, form: dict[str, Any], shown: dict[str, Any]
):
    host = await create_account("host")
    event_id = await published(client, host, form)

    [event] = await own_listed(client, host)

    assert datetime.fromisoformat(event.pop("startsAt")) == datetime.fromisoformat(form["startsAt"])
    assert event == shown | {
        "id": event_id,
        "name": "Friday Cup",
        "stage": "upcoming",
        "path": "/friday-cup",
        "paidPasses": 0,
        "canEdit": True,
        "cantConvertReason": None,
        "canCancel": True,
        "canDelete": False,
        "bracketId": None,
        "canCreateBracket": False,
    }


async def test_current_events_come_before_past_and_cancelled_ones(client: httpx.AsyncClient):
    owner = await create_account("host")
    now = clock.now()
    today = now.date()
    await create_lan(name="Past", owner=owner, first_day=today - 9 * DAY)
    await create_lan(name="Long past", owner=owner, first_day=today - 90 * DAY)
    await create_lan(name="Cancelled", owner=owner, first_day=today + 90 * DAY, cancelled_at=now)
    await create_lan(name="Soon", owner=owner, first_day=today + 9 * DAY)
    await create_lan(name="Later", owner=owner, first_day=today + 60 * DAY)
    await create_lan(
        name="Underway", owner=owner, first_day=today - 2 * DAY, last_day=today + 2 * DAY
    )
    await autumn_league(name="No start", owner=owner)

    for page_size in (1, 2, 50):
        assert await own_listed_names(client, owner, page_size=page_size) == [
            "No start",
            "Later",
            "Soon",
            "Underway",
            "Cancelled",
            "Past",
            "Long past",
        ]
    stages = {event["name"]: event["stage"] for event in await own_listed(client, owner)}
    assert stages == {
        "No start": "upcoming",
        "Later": "upcoming",
        "Soon": "upcoming",
        "Underway": "underway",
        "Cancelled": "cancelled",
        "Past": "complete",
        "Long past": "complete",
    }


@pytest.mark.parametrize("page_size", [1, 50])
async def test_the_list_can_be_only_current_or_only_finished_events(
    client: httpx.AsyncClient, page_size: int
):
    owner = await create_account("host")
    now = clock.now()
    today = now.date()
    await create_lan(name="Past", owner=owner, first_day=today - 9 * DAY)
    await create_lan(name="Cancelled", owner=owner, first_day=today + 90 * DAY, cancelled_at=now)
    await create_lan(name="Soon", owner=owner, first_day=today + 9 * DAY)
    await autumn_league(name="No start", owner=owner)

    current = await own_listed_names(client, owner, page_size=page_size, only="current")
    finished = await own_listed_names(client, owner, page_size=page_size, only="finished")

    assert current == ["No start", "Soon"]
    assert finished == ["Cancelled", "Past"]


async def test_events_with_the_same_start_or_none_are_each_listed_once(client: httpx.AsyncClient):
    owner = await create_account("host")
    lans = [await create_lan(owner=owner, first_day=date(2030, 1, 1)) for _ in range(3)]
    leagues = [await autumn_league(owner=owner, path=f"/league-{number}") for number in range(3)]

    listed = [event["id"] for event in await own_listed(client, owner, page_size=2)]

    assert len(listed) == 6
    assert set(listed[:3]) == {str(league) for league in leagues}
    assert set(listed[3:]) == {str(lan.event_id) for lan in lans}


async def test_an_owned_league_is_listed_without_dates_if_it_has_none(client: httpx.AsyncClient):
    owner = await create_account("host")
    league = await autumn_league(owner=owner)

    assert await own_listed(client, owner) == [
        {
            "id": str(league),
            "name": "Autumn League",
            "eventType": "league",
            "game": "Halo",
            "startsAt": None,
            "endDate": None,
            "timezone": None,
            "stage": "upcoming",
            "path": "/autumn-league",
            "paidPasses": 0,
            "canEdit": True,
            "cantConvertReason": None,
            "canCancel": True,
            "canDelete": False,
            "bracketId": None,
            "canCreateBracket": False,
            "canConvert": False,
        }
    ]


async def test_a_league_between_seasons_is_current_and_hides_last_seasons_dates(
    client: httpx.AsyncClient,
):
    owner = await create_account("host")
    now = clock.now()
    seasonal = {"seasonality": None, "seasons": ["fall"], "timezone": "America/New_York"}
    await autumn_league(
        name="Between seasons", path="/between", owner=owner, starts_at=now - 90 * DAY, **seasonal
    )
    await autumn_league(
        name="In season",
        path="/in-season",
        owner=owner,
        starts_at=now - 9 * DAY,
        end_date=(now + 9 * DAY).date(),
        **seasonal,
    )

    between, in_season = await own_listed(client, owner, page_size=1)

    assert (between["name"], between["stage"]) == ("Between seasons", "upcoming")
    assert (between["startsAt"], between["endDate"], between["timezone"]) == (None, None, None)
    assert (in_season["name"], in_season["stage"]) == ("In season", "underway")
    assert datetime.fromisoformat(in_season["startsAt"]) == now - 9 * DAY
    assert in_season["timezone"] == "America/New_York"


async def test_dates_without_a_timezone_are_eastern(client: httpx.AsyncClient):
    owner = await create_account("host")
    starts_at = datetime(2030, 1, 1, 20, tzinfo=ZoneInfo("America/New_York"))
    await autumn_league(owner=owner, seasonality=None, starts_at=starts_at)

    [league] = await own_listed(client, owner)

    assert datetime.fromisoformat(league["startsAt"]) == starts_at
    assert league["timezone"] == "America/New_York"


async def test_only_the_accounts_own_listed_events_are_there(client: httpx.AsyncClient):
    owner, someone_else = await create_account("host"), await create_account("host")
    await create_lan(name="Own", owner=owner)
    await create_lan(name="Someone else's", owner=someone_else)
    # Hosting an event gives nobody access: only its owner lists it.
    await create_lan(name="Owned by someone else", host=owner, owner=someone_else)
    await create_lan(name="Nobody's")

    assert await own_listed_names(client, owner) == ["Own"]
    assert sorted(await own_listed_names(client, someone_else)) == [
        "Owned by someone else",
        "Someone else's",
    ]
    assert await own_listed(client, await create_account()) == []


async def test_hosted_events_platforms_and_league_parents_arent_listed_events(
    client: httpx.AsyncClient,
):
    hosted = await create_event()
    owner = hosted.host
    await make_league_hosted(await autumn_league(owner=owner))
    platform = {
        "name": "Ladder",
        "game": "Halo",
        "url": "https://example.com",
        "path": "/ladder",
        "header_img": "header.webp",
        "banner_img": "banner.webp",
    }
    await create_wager(owner=owner, **platform)
    await create_head_to_head(owner=owner, **platform)
    await create_league_parent(owner=owner, name="Parent", path="/parent", game="Halo")

    assert await own_listed(client, owner) == []


async def test_a_cancelled_event_moves_to_the_end(client: httpx.AsyncClient):
    owner = await create_account("host")
    cancelled = await create_lan(name="Cancelled", owner=owner, first_day=date(2030, 2, 1))
    await create_lan(name="Current", owner=owner, first_day=date(2030, 1, 1))
    assert await own_listed_names(client, owner) == ["Cancelled", "Current"]

    json_object(await cancel(client, cancelled.event_id, owner))

    assert await own_listed_names(client, owner) == ["Current", "Cancelled"]


async def test_listing_own_events_needs_a_login(client: httpx.AsyncClient):
    assert_refused(await client.get(OWN_LISTED), 401, "Not authenticated")


@pytest.mark.parametrize(
    "cursor",
    [
        "nonsense",
        f"2|2030-01-01T00:00:00+00:00|{EVENT_ID}",
        f"1|yesterday|{EVENT_ID}",
        "1|2030-01-01T00:00:00+00:00|event",
        f"1|2030-01-01T00:00:00|{EVENT_ID}",
    ],
    ids=["no parts", "unknown group", "no time", "no id", "time without an offset"],
)
async def test_a_cursor_that_isnt_one_is_refused(client: httpx.AsyncClient, cursor: str):
    owner = await create_account("host")

    refused = await client.get(OWN_LISTED, params={"cursor": cursor}, headers=owner.headers)

    assert_refused(refused, 422, "Bad cursor.")
