import httpx

from tests.support.accounts import Account, create_account
from tests.support.hosted_events import (
    award,
    event_page,
    live_event,
    pairings,
    post_event,
    ready_matches,
    rule,
)
from tests.support.responses import json_object

# Hosts' format list and hosted event creation leave out listed-only formats, such as
# Groups + Double Elimination (#160).


async def post_halo_lan(client: httpx.AsyncClient, host: Account, format_: str) -> httpx.Response:
    return await post_event(
        client,
        host,
        eventType="lan",
        game="halo",
        gameTitle="halo_combat_evolved",
        format=format_,
    )


async def test_hosts_format_list_leaves_out_listed_only_formats(client: httpx.AsyncClient):
    meta = json_object(await client.get("/brackets/meta"))

    assert [format_["key"] for format_ in meta["formats"]] == [
        "single_elim",
        "double_elim",
        "round_robin",
        "swiss",
    ]


async def test_hosts_cant_create_an_event_with_a_listed_only_format(client: httpx.AsyncClient):
    host = await create_account("host")

    refused = await post_halo_lan(client, host, "groups_double_elim")
    allowed = await post_halo_lan(client, host, "double_elim")

    assert refused.status_code == 422, refused.text
    assert json_object(allowed)["format"] == "double_elim"


async def test_changing_a_swiss_round_1_result_leaves_round_2_pairings_as_they_are(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client, format="swiss", best_of=1)
    for code in ("sw0m0", "sw0m1"):
        played = await rule(client, event, code, award("a", best_of=1), event.host)
    assert pairings(played, entries) == [[(1, 3), (2, 4)], [(1, 2), (3, 4)]]

    changed = await rule(client, event, "sw0m0", award("b", best_of=1), event.host)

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
    while ready := ready_matches(page):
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
        page = await rule(client, event, code, award("a" if a_wins else "b", best_of=1), event.host)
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
