from typing import Any

import httpx
import pytest

from tests.support.hosted_events import (
    Entry,
    HostedEvent,
    add_entries,
    add_entry,
    add_event_admin,
    create_event,
    create_team,
    entered_teams,
    entry_ids,
    event_page,
    leave_team,
    publish_bracket,
    pull_out,
    register,
    save_draft_bracket,
    seed_and_publish,
)
from tests.support.notifications import about_event, notifications
from tests.support.responses import assert_refused, json_object
from tests.support.wallets import WalletBalances, wallet_balances

STALE = (
    "The entrants changed since this bracket was seeded, so it's been rebuilt with the current "
    "field. Review the new bracket, then publish again."
)


async def save_draft(
    client: httpx.AsyncClient, event: HostedEvent, entries: list[Entry]
) -> dict[str, Any]:
    """The host seeds the entries in the order given. Returns the host's event page."""

    return json_object(await save_draft_bracket(client, event, entry_ids(entries), event.host))


async def set_sign_ups(
    client: httpx.AsyncClient, event: HostedEvent, sign_ups_open: bool
) -> dict[str, Any]:
    """The host closes or reopens sign-ups through the event's edit. Returns the host's page."""

    return json_object(
        await client.patch(
            f"/brackets/{event.public_id}",
            json={"registrationOpen": sign_ups_open},
            headers=event.host.headers,
        )
    )


def sides(round_: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(match["a"], match["b"]) for match in round_]


async def test_the_server_builds_the_draft_bracket_preview(client: httpx.AsyncClient):
    event = await create_event(team_size=2)
    entries = await add_entries(event, 4)
    seeds = entry_ids(entries)

    bracket = (await save_draft(client, event, entries))["bracket"]

    assert (bracket["status"], bracket["seeds"]) == ("draft", seeds)
    first_round, final = bracket["built"]["rounds"]
    assert sides(first_round) == [(seeds[0], seeds[3]), (seeds[1], seeds[2])]
    assert len(final) == 1


async def test_the_public_cant_see_a_draft_bracket(client: httpx.AsyncClient):
    event = await create_event(team_size=2)
    entries = await add_entries(event, 4)
    await save_draft(client, event, entries)

    assert (await event_page(client, event))["bracket"] is None
    assert (await event_page(client, event, entries[0].team.captain))["bracket"] is None


async def test_saving_a_draft_closes_sign_ups(client: httpx.AsyncClient):
    event = await create_event(team_size=2)

    page = await save_draft(client, event, await add_entries(event, 4))

    assert (page["stage"], page["registrationOpen"]) == ("seeding", False)
    refused = await register(client, event, await create_team(2))
    assert_refused(refused, 409, "Sign-ups are closed.")


async def test_reopening_sign_ups_in_seeding_keeps_the_draft_until_they_close_again(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=2)
    entries = await add_entries(event, 4)
    await save_draft(client, event, entries)

    reopened = await set_sign_ups(client, event, True)

    assert (reopened["stage"], reopened["bracket"]["seeds"]) == ("registration", entry_ids(entries))
    late = await register(client, event, await create_team(2))
    assert late.status_code == 200, late.text
    closed = await set_sign_ups(client, event, False)
    assert (closed["stage"], closed["bracket"]["seeds"]) == ("seeding", entry_ids(entries))


async def test_publishing_a_stale_draft_rebuilds_it_for_review(client: httpx.AsyncClient):
    event = await create_event(team_size=2)
    entries = await add_entries(event, 4)
    await save_draft(client, event, entries)
    pulled_out = await pull_out(client, event, entries[1].team.captain)
    assert pulled_out.status_code == 200, pulled_out.text
    late = await add_entry(event, await create_team(2))

    refused = await publish_bracket(client, event, event.host)

    assert_refused(refused, 409, STALE)
    bracket = (await event_page(client, event, event.host))["bracket"]
    assert (bracket["status"], bracket["seeds"]) == (
        "draft",
        entry_ids((entries[0], entries[2], entries[3], late)),
    )
    assert (await publish_bracket(client, event, event.host)).status_code == 200


async def test_the_published_first_round_pairs_seed_1_against_4_and_2_against_3(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=2)
    seeds = entry_ids(await add_entries(event, 4))

    _, published = await seed_and_publish(client, event, seeds, event.host)

    first_round = published["bracket"]["built"]["rounds"][0]
    assert sides(first_round) == [(seeds[0], seeds[3]), (seeds[1], seeds[2])]
    assert {code: match["state"] for code, match in published["bracket"]["matches"].items()} == {
        "r0m0": "ready",
        "r0m1": "ready",
    }


async def test_publishing_is_refused_below_the_events_minimum(client: httpx.AsyncClient):
    event = await create_event(team_size=2, min_entrants=3)
    await save_draft(client, event, await add_entries(event, 2))

    refused = await publish_bracket(client, event, event.host)

    assert_refused(
        refused,
        409,
        "Only 2 signed up, and this event needs at least 3 to start. It can start once more sign up.",
    )
    assert (await event_page(client, event, event.host))["bracket"]["status"] == "draft"


async def test_an_event_admin_can_publish_and_registration_closes(client: httpx.AsyncClient):
    event = await create_event(team_size=2)
    admin = await add_event_admin(client, event)
    await save_draft(client, event, await add_entries(event, 4))

    published = json_object(await publish_bracket(client, event, admin))

    assert (published["stage"], published["registrationOpen"]) == ("live", False)
    refused = await register(client, event, await create_team(2))
    assert_refused(refused, 409, "Sign-ups are closed.")


@pytest.mark.parametrize("field_changed", [False, True], ids=["published", "rebuilt"])
async def test_publishing_drops_refunds_and_tells_entries_still_short_of_players(
    client: httpx.AsyncClient, field_changed: bool
):
    event = await create_event(team_size=2, entry_fee_cents=1000)
    entries = await add_entries(event, 4)
    await save_draft(client, event, entries)
    short = entries[3].team
    await leave_team(client, short, short.players[1])
    if field_changed:
        await add_entry(event, await create_team(2))

    response = await publish_bracket(client, event, event.host)

    if field_changed:
        assert_refused(response, 409, STALE)
    else:
        assert response.status_code == 200, response.text
    assert short.public_id not in await entered_teams(client, event)
    assert await wallet_balances(client, short.captain) == WalletBalances(deposited=2000)
    assert await notifications(client, short.captain) == {
        "team_pending": about_event(event) | {"team_name": short.name, "have": 1, "need": 2},
        "entry_dropped": about_event(event) | {"team_name": short.name},
        "entry_refunded": about_event(event) | {"amount_cents": 2000},
    }


async def test_every_picked_player_in_a_ready_match_is_told_about_it(client: httpx.AsyncClient):
    event = await create_event(team_size=2)
    entries = await add_entries(event, 4, players=3)

    await seed_and_publish(client, event, entry_ids(entries), event.host)

    for entry, opponent, match_id in (
        (entries[0], entries[3], "r0m0"),
        (entries[3], entries[0], "r0m0"),
        (entries[1], entries[2], "r0m1"),
        (entries[2], entries[1], "r0m1"),
    ):
        captain, picked, unpicked = entry.team.players
        for player in (captain, picked):
            assert await notifications(client, player) == {
                "match_ready": about_event(event)
                | {"match_id": match_id, "opponent": opponent.team.name}
            }
        assert await notifications(client, unpicked) == {}
