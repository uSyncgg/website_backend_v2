import uuid
from datetime import UTC, datetime

import httpx
from sqlalchemy import update

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.host_data import Events
from tests.support.accounts import Account, add_profile, create_account, create_staff
from tests.support.completed_events import complete_event
from tests.support.event_drafts import LISTED_TOURNAMENT, published
from tests.support.hosted_events import add_entries, create_event, posted
from tests.support.listed_brackets import create_bracket
from tests.support.listings import (
    autumn_league,
    create_head_to_head,
    create_league_parent,
    create_wager,
)
from tests.support.passes import add_tier, create_lan
from tests.support.profile_events import profile_events, profile_events_url
from tests.support.responses import assert_refused
from tests.support.whole_events import DAY, cancel

# The events a host profile runs, hosted and listed in one list, as visitors to it see them.


async def names(client: httpx.AsyncClient, host: Account, *, page_size: int = 50) -> list[str]:
    events = await profile_events(client, host.profile_public_id, page_size=page_size)
    return [event["name"] for event in events]


async def test_a_visitor_sees_hosted_and_listed_events_in_one_list(client: httpx.AsyncClient):
    host = await create_account("host")
    listed_id = await published(
        client, host, LISTED_TOURNAMENT | {"timezone": "America/Chicago", "endDate": "2030-01-06"}
    )
    hosted_id = await posted(client, host, name="Hosted Cup", startsAt="2030-01-01T18:00:00Z")

    listed, hosted = await profile_events(client, host.profile_public_id)

    assert datetime.fromisoformat(listed.pop("startsAt")) == datetime(2030, 1, 5, 3, tzinfo=UTC)
    assert listed == {
        "id": listed_id,
        "bracketPublicId": None,
        "name": "Friday Cup",
        "eventType": "tournament",
        "game": "Call of Duty",
        "endDate": "2030-01-06",
        "timezone": "America/Chicago",
        "stage": "upcoming",
        "path": "/friday-cup",
    }
    assert datetime.fromisoformat(hosted.pop("startsAt")) == datetime(2030, 1, 1, 18, tzinfo=UTC)
    assert hosted.pop("id") != hosted_id
    assert hosted == {
        "bracketPublicId": hosted_id,
        "name": "Hosted Cup",
        "eventType": "tournament",
        "game": "Call of Duty",
        "endDate": None,
        "timezone": "America/New_York",
        "stage": "registration",
        "path": "/hosted-cup",
    }


async def test_current_events_come_first_then_past_ones(client: httpx.AsyncClient):
    now = clock.now()
    today = now.date()
    finished = await create_event(name="Hosted past", starts_at=now - 20 * DAY)
    host = finished.host
    await complete_event(finished, await add_entries(finished, 2))
    await create_lan(name="Past", host=host, first_day=today - 9 * DAY)
    await create_lan(name="Long past", host=host, first_day=today - 90 * DAY)
    await create_lan(name="Soon", host=host, first_day=today + 9 * DAY)
    await posted(client, host, name="Hosted later", startsAt=(now + 30 * DAY).isoformat())
    await create_lan(name="Later", host=host, first_day=today + 60 * DAY)
    await create_lan(
        name="Underway", host=host, first_day=today - 2 * DAY, last_day=today + 2 * DAY
    )
    await autumn_league(name="No start", owner=host, host_profile_id=host.profile_id)

    for page_size in (1, 2, 50):
        assert await names(client, host, page_size=page_size) == [
            "No start",
            "Later",
            "Hosted later",
            "Soon",
            "Underway",
            "Past",
            "Hosted past",
            "Long past",
        ]
    events = await profile_events(client, host.profile_public_id)
    assert {event["name"]: event["stage"] for event in events} == {
        "No start": "upcoming",
        "Later": "upcoming",
        "Hosted later": "registration",
        "Soon": "upcoming",
        "Underway": "underway",
        "Past": "complete",
        "Hosted past": "complete",
        "Long past": "complete",
    }


async def test_a_league_without_dates_has_none(client: httpx.AsyncClient):
    host = await create_account("host")
    await autumn_league(owner=host, host_profile_id=host.profile_id)

    [league] = await profile_events(client, host.profile_public_id)

    assert (league["startsAt"], league["endDate"], league["timezone"]) == (None, None, None)
    assert (league["eventType"], league["game"], league["path"]) == (
        "league",
        "Halo",
        "/autumn-league",
    )


async def test_cancelled_events_are_left_out(client: httpx.AsyncClient):
    event = await create_event()
    host = event.host
    lan = await create_lan(host=host)
    assert await names(client, host) == ["Test LAN", event.name]

    for event_id in (event.public_id, lan.event_id):
        assert (await cancel(client, event_id, host)).status_code == 200

    assert await names(client, host) == []


async def test_events_go_by_the_profile_shown_on_them_not_the_account(client: httpx.AsyncClient):
    host = await create_account("host")
    venue = await add_profile(host, "venue")
    other = await create_account("host")
    await create_lan(name="As the host", host=host)
    await create_lan(name="As the venue", host=venue)
    await create_lan(name="With no host", owner=host)
    await create_lan(name="Owned by another account", host=host, owner=other)
    await create_lan(name="Shown as another host", host=other, owner=host)

    assert sorted(await names(client, host)) == ["As the host", "Owned by another account"]
    assert await names(client, venue) == ["As the venue"]


async def test_a_listed_lans_bracket_isnt_an_event_of_its_own(client: httpx.AsyncClient):
    host, staff = await create_account("host"), await create_staff()
    lan = await create_lan(name="Basai", host=host)
    await add_tier(lan, requires_team=True)
    assert (await create_bracket(client, staff, lan)).status_code == 201

    [event] = await profile_events(client, host.profile_public_id)

    assert (event["id"], event["name"]) == (str(lan.event_id), "Basai")
    # Its page is the LAN's, not its bracket's.
    assert (event["bracketPublicId"], event["stage"]) == (None, "upcoming")


async def halo_leagues(host: Account | None, **fields: str) -> uuid.UUID:
    """A League Parent of Halo leagues."""

    return await create_league_parent(
        host=host, **{"name": "Halo Leagues", "game": "Halo", "path": "/halo-leagues"} | fields
    )


async def checkmate(host: Account) -> uuid.UUID:
    """A wager platform."""

    return await create_wager(
        host=host, name="Checkmate", game="Warzone", path="/checkmate", url="https://example.com"
    )


async def test_league_parents_and_platforms_show_without_dates_or_a_stage(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    parent_id = await halo_leagues(host)
    wager_id = await checkmate(host)
    head_to_head_id = await create_head_to_head(
        host=host, name="Scrims", game="Valorant", path="/scrims", url="https://example.com"
    )

    events = await profile_events(client, host.profile_public_id)

    undated = {
        "bracketPublicId": None,
        "startsAt": None,
        "endDate": None,
        "timezone": None,
        "stage": None,
    }
    assert {event["id"]: event for event in events} == {
        str(parent_id): undated
        | {
            "id": str(parent_id),
            "name": "Halo Leagues",
            "eventType": "league_parent",
            "game": "Halo",
            "path": "/halo-leagues",
        },
        str(wager_id): undated
        | {
            "id": str(wager_id),
            "name": "Checkmate",
            "eventType": "wager",
            "game": "Warzone",
            "path": "/checkmate",
        },
        str(head_to_head_id): undated
        | {
            "id": str(head_to_head_id),
            "name": "Scrims",
            "eventType": "head-to-head",
            "game": "Valorant",
            "path": "/scrims",
        },
    }


async def test_an_older_league_parents_path_gets_its_leading_slash(client: httpx.AsyncClient):
    host = await create_account("host")
    await halo_leagues(host, path="halo-leagues")

    [parent] = await profile_events(client, host.profile_public_id)

    assert parent["path"] == "/halo-leagues"


async def test_league_parents_and_platforms_come_before_events_with_dates(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    today = clock.now().date()
    await create_lan(name="Past", host=host, first_day=today - 9 * DAY)
    await create_lan(name="Soon", host=host, first_day=today + 9 * DAY)
    await halo_leagues(host)
    await checkmate(host)

    for page_size in (1, 2, 50):
        *undated, second_last, last = await names(client, host, page_size=page_size)
        assert sorted(undated) == ["Checkmate", "Halo Leagues"]
        assert (second_last, last) == ("Soon", "Past")


async def test_a_league_parent_stands_for_the_divisions_its_page_lists(client: httpx.AsyncClient):
    host = await create_account("host")
    await halo_leagues(host)
    division = {"owner": host, "host_profile_id": host.profile_id, "group": "Halo Leagues"}
    await autumn_league(name="Open", path="/open", **division)
    await autumn_league(
        name="Last year's",
        path="/last-years",
        seasonality=None,
        starts_at=clock.now() - 90 * DAY,
        end_date=(clock.now() - 60 * DAY).date(),
        timezone="America/New_York",
        **division,
    )
    await autumn_league(name="On its own", owner=host, host_profile_id=host.profile_id)

    shown = await names(client, host)

    assert sorted(shown) == ["Halo Leagues", "Last year's", "On its own"]


async def test_a_division_shows_when_its_league_parent_has_another_host(client: httpx.AsyncClient):
    host, other = await create_account("host"), await create_account("host")
    await halo_leagues(other)
    await autumn_league(host_profile_id=host.profile_id, group="Halo Leagues")

    assert await names(client, host) == ["Autumn League"]
    assert await names(client, other) == ["Halo Leagues"]


async def test_taking_the_host_off_takes_it_off_the_profile(client: httpx.AsyncClient):
    host = await create_account("host")
    listing_ids = [await halo_leagues(host), await checkmate(host)]
    assert len(await names(client, host)) == 2

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(Events).where(Events.id.in_(listing_ids)).values(host_profile_id=None)
        )

    assert await names(client, host) == []


async def test_a_profile_without_events_has_an_empty_list(client: httpx.AsyncClient):
    host = await create_account("host")

    assert await profile_events(client, host.profile_public_id) == []


async def test_a_profile_that_doesnt_exist_isnt_found(client: httpx.AsyncClient):
    assert_refused(await client.get(profile_events_url("nobody")), 404, "User does not exist.")


async def test_a_bad_cursor_is_refused(client: httpx.AsyncClient):
    host = await create_account("host")

    answer = await client.get(
        profile_events_url(host.profile_public_id), params={"cursor": "nonsense"}
    )

    assert_refused(answer, 422, "Bad cursor.")


async def test_the_url_the_live_site_calls_for_listed_events_stays_not_found(
    client: httpx.AsyncClient,
):
    """It adds what it gets there to its own list of hosted events, so they'd show twice."""

    host = await create_account("host")
    await create_lan(host=host)

    answer = await client.get(f"/users/profiles/{host.profile_public_id}/events")

    assert_refused(answer, 404, "Not Found")
