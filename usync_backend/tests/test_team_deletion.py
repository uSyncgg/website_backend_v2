import httpx

from tests.support.hosted_events import (
    Team,
    add_entries,
    add_entry,
    award,
    cancel_as_host,
    create_event,
    create_team,
    entered_teams,
    entry_ids,
    event_balance,
    event_page,
    go_live,
    live_event,
    ready_matches,
    rule,
    save_draft_bracket,
)
from tests.support.wallets import WalletBalances, wallet_balances


async def test_a_team_playing_in_a_live_bracket_cant_be_deleted(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    team = entries[0].team

    response = await delete_team(client, team)

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        f"{team.name} is playing in {event.name}. "
        "You can delete the team once the event is finished."
    )
    assert (await client.get(f"/teams/{team.public_id}")).status_code == 200


async def test_the_refusal_names_every_live_event_the_team_is_playing_in(
    client: httpx.AsyncClient,
):
    team = await create_team(2)
    events = [await create_event(), await create_event()]
    for event in events:
        await go_live(event, [await add_entry(event, team), *await add_entries(event, 3)])
    first, second = sorted(event.name for event in events)

    response = await delete_team(client, team)

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        f"{team.name} is playing in {first} and {second}. "
        "You can delete the team once the events are finished."
    )


async def test_a_refused_deletion_leaves_the_teams_upcoming_entries_and_their_fees(
    client: httpx.AsyncClient,
):
    team = await create_team(2)
    upcoming = await create_event(entry_fee_cents=1250)
    upcoming_entry = await add_entry(upcoming, team)
    others = await add_entries(upcoming, 3)
    live = await create_event()
    await go_live(live, [await add_entry(live, team), *await add_entries(live, 3)])

    response = await delete_team(client, team)

    assert response.status_code == 409, response.text
    assert await entered_teams(client, upcoming) == [
        entry.team.public_id for entry in [upcoming_entry, *others]
    ]
    assert await wallet_balances(client, team.captain) == WalletBalances()
    assert await event_balance(upcoming) == 4 * 2500


async def test_a_team_in_a_cancelled_live_event_can_be_deleted(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    cancelled = await cancel_as_host(client, event)
    assert cancelled.status_code == 200, cancelled.text
    team = entries[0].team

    response = await delete_team(client, team)

    assert response.status_code == 204, response.text
    assert (await client.get(f"/teams/{team.public_id}")).status_code == 404


async def test_a_team_whose_bracket_has_finished_can_be_deleted_and_its_entry_stays(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client, best_of=1)
    page = await event_page(client, event, event.host)
    while ready := ready_matches(page):
        page = await rule(client, event, ready[0], award("a", best_of=1), event.host)
    assert page["stage"] == "complete"
    team = entries[0].team

    response = await delete_team(client, team)

    assert response.status_code == 204, response.text
    assert (await client.get(f"/teams/{team.public_id}")).status_code == 404
    assert [entrant["name"] for entrant in (await event_page(client, event))["entrants"]] == [
        entry.team.name for entry in entries
    ]


async def test_deleting_a_team_before_its_bracket_is_published_drops_and_refunds_its_entry(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=2, entry_fee_cents=1250)
    team = await create_team(2)
    others = await add_entries(event, 3)
    entries = [await add_entry(event, team), *others]
    drafted = await save_draft_bracket(client, event, entry_ids(entries), event.host)
    assert drafted.status_code == 200, drafted.text

    response = await delete_team(client, team)

    assert response.status_code == 204, response.text
    assert await entered_teams(client, event) == [entry.team.public_id for entry in others]
    assert await wallet_balances(client, team.captain) == WalletBalances(deposited=2500)
    assert await event_balance(event) == 3 * 2500


async def delete_team(client: httpx.AsyncClient, team: Team) -> httpx.Response:
    return await client.delete(f"/teams/{team.public_id}", headers=team.captain.headers)
