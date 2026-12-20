from collections.abc import Sequence

import httpx
import pytest

from tests.support.accounts import Account, add_player_profile
from tests.support.hosted_events import (
    HostedEvent,
    Team,
    add_entries,
    add_entry,
    add_event_admin,
    add_to_team,
    create_event,
    create_team,
    entry_ids,
    leave_team,
    live_event,
    save_draft_bracket,
    shown_entrant,
)
from tests.support.responses import assert_refused, json_object


async def pick_roster(
    client: httpx.AsyncClient, event: HostedEvent, team: Team, players: Sequence[Account]
) -> httpx.Response:
    """The team's captain changes who plays for its entry."""

    return await client.put(
        f"/brackets/{event.public_id}/registration/players",
        json={"players": [player.profile_public_id for player in players]},
        headers=team.captain.headers,
    )


async def test_a_picked_player_leaving_the_team_makes_the_entry_need_players_until_replaced(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=2)
    team = await create_team(3)
    captain, leaving, replacement = team.players
    await add_entry(event, team)

    await leave_team(client, team, leaving)

    entrant = await shown_entrant(client, event, team)
    assert (entrant["status"], entrant["roster"]) == ("needs_players", [captain.username])

    picked = await pick_roster(client, event, team, [captain, replacement])

    assert picked.status_code == 200, picked.text
    entrant = await shown_entrant(client, event, team)
    assert (entrant["status"], set(entrant["roster"])) == (
        "signed_up",
        {captain.username, replacement.username},
    )


async def test_a_draft_seeding_with_an_entry_that_needs_players_is_refused(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=2)
    entries = await add_entries(event, 3)
    short = entries[2].team
    await leave_team(client, short, short.players[1])

    seeded = await save_draft_bracket(client, event, entry_ids(entries), event.host)

    assert_refused(
        seeded,
        422,
        "Seeds must be signed-up entrants, each once. "
        "Entrants that still need players can't be seeded.",
    )


@pytest.mark.parametrize("runner", ["host", "event admin"])
async def test_the_host_or_an_event_admin_cant_be_picked_when_changing_the_roster(
    client: httpx.AsyncClient, runner: str
):
    event = await create_event(team_size=2)
    team = await create_team(2)
    await add_entry(event, team)
    if runner == "host":
        running = await add_player_profile(event.host)
    else:
        running = await add_event_admin(client, event)
    await add_to_team(team, running)

    refused = await pick_roster(client, event, team, [team.captain, running])

    assert_refused(
        refused, 409, f"{running.username} is helping run this event, so they can't play in it."
    )
    assert set((await shown_entrant(client, event, team))["roster"]) == {
        player.username for player in team.players
    }


async def test_a_live_events_rosters_are_locked_but_its_teams_stay_editable(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client)
    team = entries[0].team
    captain, teammate = team.players

    refused = await pick_roster(client, event, team, [teammate, captain])
    removed = await client.delete(
        f"/teams/{team.public_id}/members/{teammate.profile_public_id}", headers=captain.headers
    )

    assert_refused(refused, 409, "The event has started, so its roster is locked.")
    members = json_object(removed)["members"]
    assert [member["username"] for member in members] == [captain.username]
    entrant = await shown_entrant(client, event, team)
    assert (entrant["status"], set(entrant["roster"])) == (
        "signed_up",
        {captain.username, teammate.username},
    )
