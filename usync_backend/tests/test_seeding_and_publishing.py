import httpx
import pytest

from tests.support.accounts import Account
from tests.support.hosted_events import (
    Entry,
    HostedEvent,
    add_entry,
    add_event_admin,
    create_event,
    create_team,
    event_page,
    seed_and_publish,
)
from tests.support.notifications import notifications
from tests.support.wallets import WalletBalances, wallet_balances

STALE = (
    "The entrants changed since this bracket was seeded, so it's been rebuilt with the current "
    "field. Review the new bracket, then publish again."
)


async def save_draft(
    client: httpx.AsyncClient, event: HostedEvent, entries: list[Entry]
) -> httpx.Response:
    """The host seeds the entries in the order given."""

    saved = await client.put(
        f"/brackets/{event.public_id}/bracket",
        json={"seeds": [str(entry.id) for entry in entries]},
        headers=event.host.headers,
    )
    assert saved.status_code == 200, saved.text
    return saved


async def publish(
    client: httpx.AsyncClient, event: HostedEvent, manager: Account | None = None
) -> httpx.Response:
    """The manager publishes the draft bracket: the host unless told otherwise."""

    publisher = event.host if manager is None else manager
    return await client.post(
        f"/brackets/{event.public_id}/bracket/publish", headers=publisher.headers
    )


async def four_entries(event: HostedEvent) -> list[Entry]:
    return [await add_entry(event, await create_team(2)) for _ in range(4)]


async def test_the_server_builds_the_draft_bracket_preview(client: httpx.AsyncClient):
    event = await create_event(team_size=2)
    entries = await four_entries(event)
    seeds = [str(entry.id) for entry in entries]

    bracket = (await save_draft(client, event, entries)).json()["bracket"]

    assert (bracket["status"], bracket["seeds"]) == ("draft", seeds)
    first_round, final = bracket["built"]["rounds"]
    assert [(match["a"], match["b"]) for match in first_round] == [
        (seeds[0], seeds[3]),
        (seeds[1], seeds[2]),
    ]
    assert len(final) == 1


async def test_the_public_cant_see_a_draft_bracket(client: httpx.AsyncClient):
    event = await create_event(team_size=2)
    entries = await four_entries(event)
    await save_draft(client, event, entries)

    assert (await event_page(client, event))["bracket"] is None
    assert (await event_page(client, event, entries[0].team.captain))["bracket"] is None


async def test_publishing_a_stale_draft_rebuilds_it_for_review(client: httpx.AsyncClient):
    event = await create_event(team_size=2)
    entries = await four_entries(event)
    await save_draft(client, event, entries)
    pulled_out = await client.delete(
        f"/brackets/{event.public_id}/registration", headers=entries[1].team.captain.headers
    )
    assert pulled_out.status_code == 200, pulled_out.text
    late = await add_entry(event, await create_team(2))

    refused = await publish(client, event)

    assert (refused.status_code, refused.json()["detail"]) == (409, STALE)
    bracket = (await event_page(client, event, event.host))["bracket"]
    assert (bracket["status"], bracket["seeds"]) == (
        "draft",
        [str(entry.id) for entry in (entries[0], entries[2], entries[3], late)],
    )
    assert (await publish(client, event)).status_code == 200


async def test_the_published_first_round_pairs_seed_1_against_4_and_2_against_3(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=2)
    seeds = [str(entry.id) for entry in await four_entries(event)]

    _, published = await seed_and_publish(client, event.public_id, seeds, event.host)

    first_round = published["bracket"]["built"]["rounds"][0]
    assert [(match["a"], match["b"]) for match in first_round] == [
        (seeds[0], seeds[3]),
        (seeds[1], seeds[2]),
    ]
    assert {code: match["state"] for code, match in published["bracket"]["matches"].items()} == {
        "r0m0": "ready",
        "r0m1": "ready",
    }


async def test_publishing_is_refused_below_the_events_minimum(client: httpx.AsyncClient):
    event = await create_event(team_size=2, min_entrants=3)
    await save_draft(
        client, event, [await add_entry(event, await create_team(2)) for _ in range(2)]
    )

    refused = await publish(client, event)

    assert (refused.status_code, refused.json()["detail"]) == (
        409,
        "Only 2 signed up, and this event needs at least 3 to start. It can start once more sign up.",
    )
    assert (await event_page(client, event, event.host))["bracket"]["status"] == "draft"


async def test_an_event_admin_can_publish_and_registration_closes(client: httpx.AsyncClient):
    event = await create_event(team_size=2)
    admin = await add_event_admin(client, event)
    await save_draft(client, event, await four_entries(event))

    published = await publish(client, event, admin)

    assert published.status_code == 200, published.text
    assert (published.json()["stage"], published.json()["registrationOpen"]) == ("live", False)
    team = await create_team(2)
    refused = await client.post(
        f"/brackets/{event.public_id}/registration",
        json={
            "teamId": team.public_id,
            "players": [player.profile_public_id for player in team.players],
            "email": team.captain.email,
        },
        headers=team.captain.headers,
    )
    assert (refused.status_code, refused.json()["detail"]) == (409, "Sign-ups are closed.")


@pytest.mark.parametrize("field_changed", [False, True], ids=["published", "rebuilt"])
async def test_publishing_drops_refunds_and_tells_entries_still_short_of_players(
    client: httpx.AsyncClient, field_changed: bool
):
    event = await create_event(team_size=2, entry_fee_cents=1000)
    entries = [await add_entry(event, await create_team(2)) for _ in range(4)]
    await save_draft(client, event, entries)
    short = entries[3].team
    left = await client.post(f"/teams/{short.public_id}/leave", headers=short.players[1].headers)
    assert left.status_code == 204, left.text
    if field_changed:
        await add_entry(event, await create_team(2))

    response = await publish(client, event)

    if field_changed:
        assert (response.status_code, response.json()["detail"]) == (409, STALE)
    else:
        assert response.status_code == 200, response.text
    page = await event_page(client, event)
    assert short.public_id not in [entrant["teamId"] for entrant in page["entrants"]]
    assert await wallet_balances(client, short.captain) == WalletBalances(deposited=2000)
    about_event = {"event_id": event.public_id, "event_name": f"event-{event.public_id}"}
    assert await notifications(client, short.captain) == {
        "team_pending": about_event | {"team_name": short.name, "have": 1, "need": 2},
        "entry_dropped": about_event | {"team_name": short.name},
        "entry_refunded": about_event | {"amount_cents": 2000},
    }


async def test_every_picked_player_in_a_ready_match_is_told_about_it(client: httpx.AsyncClient):
    event = await create_event(team_size=2)
    entries = [await add_entry(event, await create_team(3)) for _ in range(4)]
    seeds = [str(entry.id) for entry in entries]

    await seed_and_publish(client, event.public_id, seeds, event.host)

    about_event = {"event_id": event.public_id, "event_name": f"event-{event.public_id}"}
    for entry, opponent, match_id in (
        (entries[0], entries[3], "r0m0"),
        (entries[3], entries[0], "r0m0"),
        (entries[1], entries[2], "r0m1"),
        (entries[2], entries[1], "r0m1"),
    ):
        captain, picked, unpicked = entry.team.players
        for player in (captain, picked):
            assert await notifications(client, player) == {
                "match_ready": about_event | {"match_id": match_id, "opponent": opponent.team.name}
            }
        assert await notifications(client, unpicked) == {}
