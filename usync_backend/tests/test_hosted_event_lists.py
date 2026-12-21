import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.core.db import AsyncSessionLocal
from app.models.brackets import BracketEventAdmins
from tests.support.accounts import Account, create_account, create_staff
from tests.support.completed_events import complete_event
from tests.support.hosted_events import (
    HostedEvent,
    add_entry,
    add_event_admin,
    cancel_as_host,
    create_event,
    create_team,
    event_page,
    go_live,
    live_event_with_partly_picked_entry,
)
from tests.support.listed_brackets import create_bracket
from tests.support.passes import add_tier, create_lan

# Where hosted events are shown: their own page, the game pages (discover), dashboards, profiles and
# admin invites.

SOON = datetime(2030, 1, 1, 18, tzinfo=UTC)


async def listed(
    client: httpx.AsyncClient, url: str, account: Account | None = None, **params: Any
) -> list[str]:
    """The ids of the events on every page of a list, two at a time."""

    ids: list[str] = []
    cursor = None
    while True:
        page = await client.get(
            url,
            params=params | {"limit": 2} | ({"cursor": cursor} if cursor else {}),
            headers=account.headers if account else None,
        )
        assert page.status_code == 200, page.text
        ids += [event["id"] for event in page.json()["events"]]
        cursor = page.json()["nextCursor"]
        if cursor is None:
            return ids


async def discovered(client: httpx.AsyncClient, event_type: str = "tournament") -> list[str]:
    return await listed(client, "/brackets/discover", game="call_of_duty", type=event_type)


def public_ids(events: list[HostedEvent]) -> list[str]:
    return [event.public_id for event in events]


# ---- one event ---------------------------------------------------------------------


async def test_an_event_shows_the_same_facts_everywhere(client: httpx.AsyncClient):
    event = await create_event(
        team_size=2,
        name="Friday Cup",
        event_type="lan",
        description="Bring a controller",
        starts_at=SOON,
        location_type="in_person",
        venue="Testville Arena",
    )
    admin = await create_account()
    async with AsyncSessionLocal.begin() as db:
        db.add(BracketEventAdmins(event_id=event.id, profile_id=admin.profile_id, status="pending"))
    entry = await add_entry(event, await create_team(players=2))
    player = entry.team.captain

    page = await event_page(client, event, event.host)
    [hosting] = (await client.get("/brackets/hosting", headers=event.host.headers)).json()["events"]
    [entered] = (await client.get("/brackets/entered", headers=player.headers)).json()["events"]
    [on_profile] = (await client.get(f"/brackets/profile/{event.host.profile_public_id}")).json()[
        "events"
    ]
    [card] = (
        await client.get("/brackets/discover", params={"game": "call_of_duty", "type": "lan"})
    ).json()["events"]
    [invite] = (await client.get("/brackets/admin-invites", headers=admin.headers)).json()

    facts = {
        "id": event.public_id,
        "name": "Friday Cup",
        "eventType": "lan",
        "game": "Call of Duty",
        "teamSize": "2v2",
        "hostProfile": event.host.profile_public_id,
        "stage": "registration",
    }
    for shown in (page, hosting, entered, on_profile, card):
        assert {field: shown[field] for field in facts} == facts
        assert datetime.fromisoformat(shown["startsAt"]) == SOON
    for shown in (page, card):
        assert (shown["locationType"], shown["venue"]) == ("in_person", "Testville Arena")
    assert (page["gameKey"], page["description"]) == ("call_of_duty", "Bring a controller")
    assert (page["host"]["username"], page["isEventOwner"], page["canManage"]) == (
        event.host.username,
        True,
        True,
    )
    assert (hosting["isEventOwner"], hosting["canManage"]) == (True, True)
    assert card["hostName"] == event.host.username
    assert (invite["eventName"], invite["game"]) == ("Friday Cup", "Call of Duty")
    assert datetime.fromisoformat(invite["startsAt"]) == SOON
    assert invite["host"]["username"] == event.host.username


async def test_only_a_lans_venue_is_its_lans_location(client: httpx.AsyncClient):
    league = await create_event(event_type="league", venue="Online, then Testville")

    assert (await event_page(client, league))["venue"] == "Online, then Testville"


async def test_a_staff_built_brackets_page_shows_its_lans_facts(client: httpx.AsyncClient):
    host, staff = await create_account("host"), await create_staff()
    lan = await create_lan(name="Basai", host=host, location="Testville", cancelled_at=SOON)
    await add_tier(lan, requires_team=True, team_size=4)
    created = await create_bracket(client, staff, lan, starts_at="2030-01-01T18:00:00Z")
    assert created.status_code == 201, created.text

    page = await event_page(client, created.json()["public_id"])

    assert (page["name"], page["eventType"], page["game"]) == ("Basai", "lan", "Halo")
    assert (page["teamSize"], page["venue"]) == ("4v4", "Testville")
    assert datetime.fromisoformat(page["startsAt"]) == SOON
    assert page["hostProfile"] == host.profile_public_id
    # The LAN was cancelled on its own, so its bracket wasn't.
    assert (page["stage"], page["listedLan"]) == ("seeding", True)


async def test_an_event_with_sign_ups_closed_and_no_draft_shows_as_seeding_everywhere(
    client: httpx.AsyncClient,
):
    event = await create_event(starts_at=SOON)
    entry = await add_entry(event, await create_team(players=2))
    closed = await client.patch(
        f"/brackets/{event.public_id}",
        json={"registrationOpen": False},
        headers=event.host.headers,
    )
    assert closed.status_code == 200, closed.text

    page = await event_page(client, event, event.host)
    [hosting] = (await client.get("/brackets/hosting", headers=event.host.headers)).json()["events"]
    [entered] = (await client.get("/brackets/entered", headers=entry.team.captain.headers)).json()[
        "events"
    ]
    [on_profile] = (await client.get(f"/brackets/profile/{event.host.profile_public_id}")).json()[
        "events"
    ]
    [card] = (
        await client.get(
            "/brackets/discover", params={"game": "call_of_duty", "type": "tournament"}
        )
    ).json()["events"]

    assert page["bracket"] is None
    for shown in (closed.json(), page, hosting, entered, on_profile, card):
        assert shown["stage"] == "seeding"


async def test_a_cancelled_event_shows_as_cancelled(client: httpx.AsyncClient):
    event = await create_event()
    assert (await cancel_as_host(client, event)).status_code == 200

    page = await event_page(client, event)
    [hosting] = (await client.get("/brackets/hosting", headers=event.host.headers)).json()["events"]

    assert (page["stage"], hosting["stage"]) == ("cancelled", "cancelled")


# ---- discover ----------------------------------------------------------------------


async def test_discover_lists_soonest_first_and_breaks_ties_by_id(client: httpx.AsyncClient):
    last = await create_event(starts_at=SOON + timedelta(days=1))
    tied = [await create_event(starts_at=SOON) for _ in range(5)]
    first = await create_event(starts_at=SOON - timedelta(microseconds=1))

    expected = [first, *sorted(tied, key=lambda event: event.id), last]
    assert await discovered(client) == public_ids(expected)


async def test_discover_carries_on_from_a_cursor_someone_already_has(client: httpx.AsyncClient):
    tied = sorted([await create_event(starts_at=SOON) for _ in range(3)], key=lambda e: e.id)

    page = await client.get(
        "/brackets/discover",
        params={
            "game": "call_of_duty",
            "type": "tournament",
            "cursor": f"2030-01-01T18:00:00+00:00|{tied[0].id}",
        },
    )

    assert [event["id"] for event in page.json()["events"]] == public_ids(tied[1:])


async def test_discover_leaves_out_what_a_game_page_doesnt_list(client: httpx.AsyncClient):
    long_ago = datetime.now(UTC) - timedelta(days=3)
    just_started = await create_event(starts_at=datetime.now(UTC) - timedelta(hours=23))
    live = await create_event(starts_at=long_ago)
    await go_live(live, [])
    await create_event(starts_at=long_ago)
    await create_event(event_type="league")
    complete = await create_event()
    await complete_event(complete, [])
    cancelled = await create_event()
    assert (await cancel_as_host(client, cancelled)).status_code == 200

    assert await discovered(client) == public_ids([live, just_started])
    assert await listed(client, "/brackets/discover", game="valorant", type="tournament") == []


# ---- dashboards and profiles ---------------------------------------------------------


async def test_dashboards_and_profiles_list_the_latest_start_first(client: httpx.AsyncClient):
    team = await create_team(players=2)
    events = [await create_event(starts_at=SOON + timedelta(days=days)) for days in (0, 2, 1, 1, 1)]
    for event in events:
        await add_entry(event, team)
    admin = await add_event_admin(client, events[0])
    async with AsyncSessionLocal.begin() as db:
        db.add_all(
            BracketEventAdmins(
                id=uuid.uuid4(), event_id=event.id, profile_id=admin.profile_id, status="accepted"
            )
            for event in events[1:]
        )

    tied = sorted(events[2:], key=lambda event: event.id, reverse=True)
    expected = public_ids([events[1], *tied, events[0]])
    assert await listed(client, "/brackets/entered", team.captain) == expected
    assert await listed(client, "/brackets/hosting", admin) == expected
    host = events[0].host
    assert await listed(client, "/brackets/hosting", host) == [events[0].public_id]
    assert await listed(client, f"/brackets/profile/{host.profile_public_id}") == [
        events[0].public_id
    ]


async def test_only_a_teams_owner_captains_and_picked_players_have_its_event_entered(
    client: httpx.AsyncClient,
):
    event, _, partly_picked = await live_event_with_partly_picked_entry(client)

    for account in (partly_picked.owner, *partly_picked.picked):
        assert await listed(client, "/brackets/entered", account) == [event.public_id]
    assert await listed(client, "/brackets/entered", partly_picked.unpicked_member) == []


async def test_a_staff_built_bracket_is_only_on_its_hosts_dashboard(client: httpx.AsyncClient):
    host, staff = await create_account("host"), await create_staff()
    lan = await create_lan(host=host)
    await add_tier(lan, requires_team=True)
    created = await create_bracket(client, staff, lan)

    assert await listed(client, "/brackets/discover", game="halo", type="lan") == []
    assert await listed(client, f"/brackets/profile/{host.profile_public_id}") == []
    assert await listed(client, "/brackets/hosting", host) == [created.json()["public_id"]]
