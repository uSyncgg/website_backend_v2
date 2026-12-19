from typing import Any

import httpx

from tests.support.accounts import Account, create_account
from tests.support.hosted_events import Entry, event_page, live_event, rule

A_WINS = {"action": "award", "scoreA": 1, "scoreB": 0}
B_WINS = {"action": "award", "scoreA": 0, "scoreB": 1}

# Hosts' format list and hosted event creation leave out listed-only formats, such as
# Groups + Double Elimination (#160).


async def post_event(client: httpx.AsyncClient, host: Account, fmt: str) -> httpx.Response:
    body: dict[str, Any] = {
        "hostProfile": host.profile_public_id,
        "name": "Friday Night Halo",
        "eventType": "tournament",
        "game": "halo",
        "gameTitle": "halo_combat_evolved",
        "format": fmt,
        "teamSize": "4v4",
        "bestOf": 3,
        "startsAt": "2030-01-01T18:00:00Z",
    }
    return await client.post("/brackets", json=body, headers=host.headers)


async def test_hosts_format_list_leaves_out_listed_only_formats(client: httpx.AsyncClient):
    meta = await client.get("/brackets/meta")

    assert meta.status_code == 200, meta.text
    assert [f["key"] for f in meta.json()["formats"]] == [
        "single_elim",
        "double_elim",
        "round_robin",
        "swiss",
    ]


async def test_hosts_cant_create_an_event_with_a_listed_only_format(client: httpx.AsyncClient):
    host = await create_account("host")

    refused = await post_event(client, host, "groups_double_elim")
    allowed = await post_event(client, host, "double_elim")

    assert refused.status_code == 422, refused.text
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["format"] == "double_elim"


def pairings(page: dict[str, Any], entries: list[Entry]) -> list[list[tuple[int, int]]]:
    """Each round's matches, as the seeds of their two sides."""

    seed = {str(entry.id): number for number, entry in enumerate(entries, start=1)}
    return [
        [(seed[match["a"]], seed[match["b"]]) for match in round_ if match["a"] and match["b"]]
        for round_ in page["bracket"]["built"]["rounds"]
    ]


async def test_changing_a_swiss_round_1_result_leaves_round_2_pairings_as_they_are(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client, format="swiss", best_of=1)
    for code in ("sw0m0", "sw0m1"):
        played = await rule(client, event.public_id, code, A_WINS, event.host)
    assert pairings(played, entries) == [[(1, 3), (2, 4)], [(1, 2), (3, 4)]]

    changed = await rule(client, event.public_id, "sw0m0", B_WINS, event.host)

    assert changed["bracket"]["built"]["rounds"][0][0]["winner"] == str(entries[2].id)
    assert pairings(changed, entries) == [[(1, 3), (2, 4)], [(1, 2), (3, 4)]]
    assert [match["status"] for match in changed["bracket"]["built"]["rounds"][1]] == [
        "ready",
        "ready",
    ]


async def test_a_four_entrant_double_elimination_plays_the_grand_final_reset_in_7_matches(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client, format="double_elim", best_of=1)
    top_seed = str(entries[0].id)

    page = await event_page(client, event, event.host)
    played = 0
    while ready := [
        code for code, match in page["bracket"]["matches"].items() if match["state"] == "ready"
    ]:
        code = ready[0]
        built = page["bracket"]["built"]
        [match] = [
            match
            for round_ in (*built["rounds"], *built["losersRounds"], built["grandFinal"])
            for match in round_
            if match["id"] == code
        ]
        # The top seed wins every match but the first grand final, so the lower bracket side
        # takes it and forces the reset.
        a_wins = (match["a"] == top_seed) != (code == "gf1")
        page = await rule(client, event.public_id, code, A_WINS if a_wins else B_WINS, event.host)
        played += 1

    built = page["bracket"]["built"]
    assert played == 7
    assert [match["id"] for match in built["grandFinal"]] == ["gf1", "gf2"]
    first_grand_final, reset = built["grandFinal"]
    assert first_grand_final["a"] == top_seed
    assert first_grand_final["winner"] == first_grand_final["b"]
    assert reset["winner"] == top_seed
    assert built["champion"] == top_seed
    assert built["progress"] == {"done": 7, "total": 7}
    assert page["stage"] == "complete"
