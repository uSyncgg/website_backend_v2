from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any
from unittest.mock import ANY

import httpx
import pytest

from tests.support.accounts import Account, create_account
from tests.support.hosted_events import (
    add_entries,
    add_entry,
    add_event_admin,
    award,
    create_event,
    create_team,
    decisions,
    entry_ids,
    event_page,
    live_event,
    pick_roster,
    ready_matches,
    report_score,
    revert_decision,
    rule,
    seed_and_publish,
)
from tests.support.listed_brackets import (
    ListedBracket,
    build_playoff,
    listed_bracket,
    proposed_playoff,
)
from tests.support.responses import api_schemas, as_object, json_object

# The API drops any field its response types leave out, without an error. So these check exactly
# what a bracket, its matches and its rulings contain, and that keys which don't apply are absent.

MATCH_KEYS = {
    "id",
    "round",
    "slot",
    "a",
    "b",
    "status",
    "winner",
    "loser",
    "matchId",
    "bestOf",
    "readyAt",
    "completedAt",
    "locked",
    "ruled",
}
SCORE_KEYS = {"scoreA", "scoreB", "forfeit"}

# ---- every Format ----------------------------------------------------------------


async def play_ready_matches(
    client: httpx.AsyncClient, bracket: ListedBracket
) -> AsyncIterator[dict[str, Any]]:
    """Awards each ready match to its first side until none is left, with the page after each."""

    page = await event_page(client, bracket.public_id, bracket.staff)
    while ready := ready_matches(page):
        page = await rule(client, bracket, ready[0], award("a", best_of=3), bracket.staff)
        yield page


def check_matches(built: dict[str, Any]) -> set[str]:
    """
    Checks every match has exactly the keys its status and place in the bracket call for.
    Returns the statuses seen.
    """

    placed: list[tuple[dict[str, Any], dict[str, Any]]] = [
        (match, {"group": index})
        for index, group in enumerate(built.get("groups", []))
        for round_ in group["rounds"]
        for match in round_
    ]
    placed += [(match, {}) for round_ in built["rounds"] for match in round_]
    placed += [
        (match, {"bracket": "losers"})
        for round_ in built.get("losersRounds", [])
        for match in round_
    ]
    placed += [(match, {"bracket": "grand"}) for match in built.get("grandFinal", [])]
    for match, place in placed:
        scores = SCORE_KEYS if match["status"] == "complete" else set()
        assert set(match) == MATCH_KEYS | scores | set(place), match
        assert {key: match[key] for key in place} == place
    return {match["status"] for match, _ in placed}


ELIM = {"rounds", "champion", "placements", "progress"}
DOUBLE_ELIM = ELIM | {"losersRounds", "grandFinal"}
TABLE = {"rounds", "standings", "placements", "progress"}


@pytest.mark.parametrize(
    ("format_", "entrant_count", "keys", "statuses", "match_count"),
    [
        ("single_elim", 5, ELIM, {"bye", "ready", "pending"}, 4),
        ("double_elim", 5, DOUBLE_ELIM, {"bye", "empty", "ready", "pending"}, 8),
        ("round_robin", 5, TABLE, {"ready"}, 10),
        ("swiss", 5, TABLE, {"bye", "ready", "pending"}, 6),
        ("groups_double_elim", 6, ELIM | {"groups"}, {"ready"}, 14),
    ],
)
async def test_every_format_returns_its_whole_bracket_before_during_and_after_play(
    client: httpx.AsyncClient,
    format_: str,
    entrant_count: int,
    keys: set[str],
    statuses: set[str],
    match_count: int,
):
    bracket = await listed_bracket(client, format_, entrant_count)

    draft, published = await seed_and_publish(client, bracket, bracket.seeds, bracket.staff)

    for page in (draft, published):
        built = page["bracket"]["built"]
        assert set(built) == keys
        assert check_matches(built) == statuses
        assert built["placements"] is None
        assert built["progress"] == {"done": 0, "total": ANY}

    async for page in play_ready_matches(client, bracket):
        assert set(page["bracket"]["built"]) == keys
        check_matches(page["bracket"]["built"])
    if format_ == "groups_double_elim":
        keys = keys | DOUBLE_ELIM
        seeding = await proposed_playoff(client, bracket, bracket.staff)
        built = (await build_playoff(client, bracket, seeding, bracket.staff))["bracket"]["built"]
        assert set(built) == keys
        assert check_matches(built) == {"complete", "ready", "pending"}
        async for page in play_ready_matches(client, bracket):
            check_matches(page["bracket"]["built"])

    finished = (await event_page(client, bracket.public_id))["bracket"]
    assert finished["status"] == "complete"
    assert set(finished["built"]) == keys
    assert "complete" in check_matches(finished["built"])
    assert finished["built"]["progress"] == {"done": match_count, "total": match_count}
    assert len(finished["built"]["placements"]) == 3
    assert set(finished["built"]["placements"]) <= set(bracket.seeds)
    if "champion" in keys:
        assert finished["built"]["champion"] == finished["built"]["placements"][0]


async def test_a_played_match_a_bye_and_a_waiting_match_have_their_contents(
    client: httpx.AsyncClient,
):
    bracket = await listed_bracket(client, "single_elim", 3)
    first, second, third = bracket.seeds
    await seed_and_publish(client, bracket, bracket.seeds, bracket.staff)
    waiting = await event_page(client, bracket.public_id)

    forfeit = award("b", best_of=3) | {"forfeit": True}
    await rule(client, bracket, "r0m1", forfeit, bracket.staff)

    stored = {"matchId": ANY, "bestOf": 3, "locked": False}
    unplayed = {"readyAt": None, "completedAt": None, "ruled": False}
    assert waiting["bracket"]["built"]["rounds"][1][0] == {
        "id": "r1m0",
        "round": 1,
        "slot": 0,
        "a": first,
        "b": None,
        "status": "pending",
        "winner": None,
        "loser": None,
        **stored,
        **unplayed,
    }
    bye, played = (await event_page(client, bracket.public_id))["bracket"]["built"]["rounds"][0]
    assert bye == {
        "id": "r0m0",
        "round": 0,
        "slot": 0,
        "a": first,
        "b": "__bye__",
        "status": "bye",
        "winner": first,
        "loser": "__bye__",
        **stored,
        **unplayed,
    }
    assert played == {
        "id": "r0m1",
        "round": 0,
        "slot": 1,
        "a": second,
        "b": third,
        "status": "complete",
        "winner": third,
        "loser": second,
        "scoreA": 0,
        "scoreB": 2,
        "forfeit": True,
        **stored,
        "readyAt": ANY,
        "completedAt": ANY,
        "ruled": True,
    }
    assert played["matchId"] is not None
    assert datetime.fromisoformat(played["readyAt"]) <= datetime.fromisoformat(
        played["completedAt"]
    )


async def test_round_robin_standings_have_each_entrants_record(client: httpx.AsyncClient):
    bracket = await listed_bracket(client, "round_robin", 3)
    first, second, third = bracket.seeds
    await seed_and_publish(client, bracket, bracket.seeds, bracket.staff)

    # Round 1 of 3 entrants: seed 1 sits out.
    page = await rule(client, bracket, "rr0m1", award("a", best_of=3), bracket.staff)

    assert page["bracket"]["built"]["standings"] == [
        {"id": second, "seed": 1, "played": 1, "wins": 1, "losses": 0, "diff": 2},
        {"id": first, "seed": 0, "played": 0, "wins": 0, "losses": 0, "diff": 0},
        {"id": third, "seed": 2, "played": 1, "wins": 0, "losses": 1, "diff": -2},
    ]


async def test_groups_have_their_entrants_and_standings(client: httpx.AsyncClient):
    bracket = await listed_bracket(client, "groups_double_elim", 6)
    # Snake order: group A is seeds 1, 4 and 5.
    first, _, _, fourth, fifth, _ = bracket.seeds
    await seed_and_publish(client, bracket, bracket.seeds, bracket.staff)

    page = await rule(client, bracket, "g0r0m1", award("a", best_of=3), bracket.staff)

    group = page["bracket"]["built"]["groups"][0]
    assert set(group) == {"name", "entrants", "rounds", "standings"}
    assert (group["name"], group["entrants"]) == ("A", [first, fourth, fifth])
    assert group["standings"] == [
        {"id": fourth, "place": 1, "played": 1, "wins": 1, "losses": 0, "diff": 2, "tied": False},
        {"id": first, "place": 2, "played": 0, "wins": 0, "losses": 0, "diff": 0, "tied": False},
        {"id": fifth, "place": 3, "played": 1, "wins": 0, "losses": 1, "diff": -2, "tied": False},
    ]


# ---- what each viewer gets -------------------------------------------------------


async def test_reports_reach_managers_and_the_matchs_sides_and_the_chat_link_its_picked_players(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=2)
    team = await create_team(players=3)
    entries = [await add_entry(event, team), *await add_entries(event, 3)]
    picked = await pick_roster(client, event, team, team.players[1:])
    assert picked.status_code == 200, picked.text
    await seed_and_publish(client, event, entry_ids(entries), event.host)
    admin = await add_event_admin(client, event)
    reporter = entries[3]
    await report_score(client, event, reporter, 2, 1)

    async def match_seen_by(account: Account | None) -> dict[str, Any]:
        page = await event_page(client, event, account)
        return as_object(page["bracket"]["matches"]["r0m0"])

    public = {
        "state": "awaiting",
        "reportedBy": [str(reporter.id)],
        "issues": [],
        "noShowUnlocksAt": ANY,
        "disputeClosesAt": None,
        "canAct": False,
        "canReport": False,
        "canReportNoShow": False,
        "canDispute": False,
    }
    reports = {"reports": {str(reporter.id): {"scoreA": 2, "scoreB": 1, "at": ANY}}}
    chat = {"chatId": ANY}
    may_act = {"canAct": True, "canReport": True}
    assert await match_seen_by(None) == public
    assert await match_seen_by(await create_account()) == public
    assert await match_seen_by(entries[1].team.captain) == public
    # The team's owner isn't picked: they follow the match but can't act in it or open its chat.
    assert await match_seen_by(team.captain) == public | reports
    chats = set()
    for account, expected in (
        (event.host, public | reports | chat),
        (admin, public | reports | chat),
        (reporter.team.captain, public | reports | chat | may_act),
        (team.players[1], public | reports | chat | may_act),
    ):
        seen = await match_seen_by(account)
        assert seen == expected
        chats.add(seen["chatId"])
        assert datetime.fromisoformat(seen["reports"][str(reporter.id)]["at"])
    assert len(chats) == 1
    assert None not in chats


async def test_an_entrants_event_summary_names_their_next_match(client: httpx.AsyncClient):
    event, entries = await live_event(client)

    async def viewer_match(path: str, account: Account | None) -> Any:
        response = await client.get(path, headers=account.headers if account else None)
        return json_object(response)["events"][0]["viewerMatch"]

    assert await viewer_match("/brackets/entered", entries[0].team.captain) == {
        "id": "r0m0",
        "opponent": entries[3].team.name,
    }
    assert await viewer_match("/brackets/hosting", event.host) is None
    assert await viewer_match(f"/brackets/profile/{event.host.profile_public_id}", None) is None


# ---- the decisions list ----------------------------------------------------------


async def test_the_decisions_list_has_each_ruling_with_the_result_before_and_after(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client)
    await rule(client, event, "r0m0", award("a", best_of=3) | {"forfeit": True}, event.host)
    made = await decisions(client, event, event.host)
    reverted = await revert_decision(client, event, made[0]["id"], event.host)
    assert reverted.status_code == 200, reverted.text

    listed = await decisions(client, event, event.host)

    unplayed = {"status": "ready", "scoreA": None, "scoreB": None, "winner": None}
    won = {"status": "complete", "scoreA": 2, "scoreB": 0, "winner": str(entries[0].id)}
    shared = {"id": ANY, "matchId": "r0m0", "by": event.host.username, "at": ANY}
    assert listed == [
        shared
        | {"action": "revert", "before": won, "after": unplayed}
        | {"reverted": False, "canRevert": False},
        shared
        | {"action": "forfeit", "before": unplayed, "after": won}
        | {"reverted": True, "canRevert": False},
    ]
    assert made[0]["canRevert"] is True


# ---- the API schema --------------------------------------------------------------


async def test_the_api_schema_requires_only_the_keys_that_are_always_sent(
    client: httpx.AsyncClient,
):
    schemas = await api_schemas(client)

    def optional(name: str) -> set[str]:
        return set(schemas[name]["properties"]) - set(schemas[name]["required"])

    assert optional("MatchView") == {"chatId", "reports"}
    assert optional("BracketView") == {
        "groups",
        "losersRounds",
        "grandFinal",
        "champion",
        "standings",
    }
    for match in ("UndecidedMatchView", "UnplayedMatchView", "CompleteMatchView"):
        assert optional(match) == {"bracket", "group"}
    # These have fields with defaults, which are sent even when nothing sets them.
    assert optional("EntrantOut") == set()
    assert optional("EventOut") == set()


async def test_the_api_schema_tells_a_brackets_matches_apart_by_status(client: httpx.AsyncClient):
    schemas = await api_schemas(client)

    matches = {
        "anyOf": [
            {"$ref": f"#/components/schemas/{name}"}
            for name in ("UndecidedMatchView", "UnplayedMatchView", "CompleteMatchView")
        ]
    }
    bracket, group = schemas["BracketView"]["properties"], schemas["GroupView"]["properties"]
    for rounds in (bracket["rounds"], bracket["losersRounds"], group["rounds"]):
        assert rounds["items"]["items"] == matches
    assert bracket["grandFinal"]["items"] == matches
    assert bracket["groups"]["items"] == {"$ref": "#/components/schemas/GroupView"}
    assert schemas["UndecidedMatchView"]["properties"]["status"]["enum"] == ["pending", "ready"]
    assert schemas["UnplayedMatchView"]["properties"]["status"]["enum"] == ["bye", "empty"]
    assert schemas["CompleteMatchView"]["properties"]["status"]["const"] == "complete"


async def test_the_api_schema_lists_every_match_state_ruling_and_ruled_status(
    client: httpx.AsyncClient,
):
    schemas = await api_schemas(client)

    def values(name: str, key: str) -> set[str]:
        return set(schemas[name]["properties"][key].get("enum", []))

    assert values("MatchView", "state") == {
        "ready",
        "awaiting",
        "disputed",
        "no_show",
        "locked",
        "complete",
    }
    assert values("DecisionView", "action") == {"award", "forfeit", "clear", "uphold", "revert"}
    assert values("DecisionResultView", "status") == {"ready", "complete"}
