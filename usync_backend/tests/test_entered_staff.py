import httpx

from tests.support.accounts import create_staff, make_staff
from tests.support.hosted_events import (
    add_entry,
    cancel_as_staff,
    create_event,
    create_team,
    give_to,
    pick_roster,
    pull_out,
)
from tests.support.whole_events import cancel, delete

# uSync staff can play, but another staff member acts on an event they're entered in. Every staff
# action is walked in test_event_permissions.py; this is when being entered starts and stops.

ENTERED = "You're entered in this event, so you can't act on it as uSync staff."


async def test_staff_can_act_again_once_their_entry_is_gone(client: httpx.AsyncClient):
    event = await create_event()
    team = await create_team()
    await add_entry(event, team)
    await make_staff(team.captain)
    refused = await cancel_as_staff(client, event, team.captain)
    assert refused.status_code == 403
    assert ENTERED in refused.json()["detail"]

    assert (await pull_out(client, event, team.captain)).status_code == 200

    assert (await cancel_as_staff(client, event, team.captain)).status_code == 200


async def test_being_entered_in_one_event_changes_nothing_on_others(client: httpx.AsyncClient):
    entered, other = await create_event(), await create_event()
    team = await create_team()
    await add_entry(entered, team)
    await add_entry(other, await create_team())
    await make_staff(team.captain)

    assert (await cancel_as_staff(client, other, team.captain)).status_code == 200


async def test_staff_on_an_entered_team_who_arent_picked_can_act(client: httpx.AsyncClient):
    event = await create_event()
    team = await create_team(players=3)
    await add_entry(event, team)
    unpicked = team.players[-1]
    await make_staff(unpicked)

    assert (await cancel_as_staff(client, event, unpicked)).status_code == 200


async def test_another_staff_member_can_act(client: httpx.AsyncClient):
    event = await create_event()
    team = await create_team()
    await add_entry(event, team)
    await make_staff(team.captain)

    assert (await cancel_as_staff(client, event, await create_staff())).status_code == 200


async def test_staff_who_own_an_event_their_team_entered_still_run_it_as_its_owner(
    client: httpx.AsyncClient,
):
    # A captain can enter a team its owner doesn't play for, so an event's owner can be entered.
    event = await create_event()
    team = await create_team(players=3)
    await add_entry(event, team)
    owner = team.captain
    assert (await pick_roster(client, event, team, team.players[1:])).status_code == 200
    await give_to(event, owner)
    await make_staff(owner)
    before_cancelling = await delete(client, event.public_id, owner)
    assert before_cancelling.status_code == 409
    assert "Cancel this event first" in before_cancelling.json()["detail"]

    assert (await cancel_as_staff(client, event, owner)).status_code == 403
    assert (await cancel(client, event.public_id, owner)).status_code == 200
    assert (await delete(client, event.public_id, owner)).status_code == 204
