from datetime import UTC, datetime, timedelta

import httpx

from app.core import clock
from tests.support.accounts import Account, add_profile, create_account, create_staff
from tests.support.completed_events import complete_event
from tests.support.event_drafts import LISTED_TOURNAMENT, published
from tests.support.hosted_events import add_entries, create_event, posted
from tests.support.listed_brackets import create_bracket
from tests.support.listings import autumn_league
from tests.support.passes import add_tier, create_lan
from tests.support.profile_events import profile_events, profile_events_url
from tests.support.responses import assert_refused
from tests.support.whole_events import cancel

# The events a host profile runs, hosted and listed in one list, as visitors to it see them.

DAY = timedelta(days=1)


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
