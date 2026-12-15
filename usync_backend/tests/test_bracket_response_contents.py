from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from unittest.mock import ANY

import httpx
import pytest

from tests.support.accounts import Account, create_account, create_staff
from tests.support.hosted_events import Entry, HostedEvent, add_entry, create_event, create_team
from tests.support.listed_brackets import create_bracket, create_usync_host
from tests.support.passes import add_tier, create_lan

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

A_WINS = {"action": "award", "scoreA": 2, "scoreB": 0}


async def event_page(
    client: httpx.AsyncClient, public_id: str, account: Account | None = None
) -> dict[str, Any]:
    response = await client.get(
        f"/brackets/{public_id}", headers=account.headers if account else None
    )
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    return page


async def rule(
    client: httpx.AsyncClient, public_id: str, code: str, ruling: dict[str, Any], account: Account
) -> dict[str, Any]:
    response = await client.post(
        f"/brackets/{public_id}/matches/{code}/ruling", json=ruling, headers=account.headers
    )
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    return page


async def seed_and_publish(
    client: httpx.AsyncClient, public_id: str, seeds: list[str], manager: Account
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The manager's event page with the draft, then with the published bracket."""

    url = f"/brackets/{public_id}/bracket"
    draft = await client.put(url, json={"seeds": seeds}, headers=manager.headers)
    assert draft.status_code == 200, draft.text
    published = await client.post(f"{url}/publish", headers=manager.headers)
    assert published.status_code == 200, published.text
    return draft.json(), published.json()


# ---- every Format ----------------------------------------------------------------


@dataclass(frozen=True)
class ListedBracket:
    public_id: str
    staff: Account
    seeds: list[str]


async def listed_bracket(
    client: httpx.AsyncClient, format_: str, entrant_count: int
) -> ListedBracket:
    """A listed LAN's bracket (the only kind every Format is open to), ready to be seeded."""

    staff = await create_staff(can_manage_money=False)
    await create_usync_host()
    lan = await create_lan()
    await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=2)
    groups = {"group_count": 2, "group_best_of": 3} if format_ == "groups_double_elim" else {}
    created = await create_bracket(client, staff, lan, format=format_, **groups)
    assert created.status_code == 201, created.text
    public_id = created.json()["public_id"]
    for number in range(1, entrant_count + 1):
        added = await client.post(
            f"/admin/passes/events/{lan.event_id}/bracket/entrants",
            json={"name": f"Team {number}", "gamertags": []},
            headers=staff.headers,
        )
        assert added.status_code == 201, added.text
    page = await event_page(client, public_id, staff)
    ids = {entrant["name"]: entrant["id"] for entrant in page["entrants"]}
    return ListedBracket(
        public_id, staff, [ids[f"Team {number}"] for number in range(1, entrant_count + 1)]
    )


async def build_playoff(client: httpx.AsyncClient, bracket: ListedBracket) -> dict[str, Any]:
    """Staff build the playoff bracket as proposed. Returns the event page."""

    url = f"/admin/events/{bracket.public_id}/bracket/playoff"
    preview = await client.get(url, headers=bracket.staff.headers)
    assert preview.status_code == 200, preview.text
    seeding = {side: preview.json()[side] for side in ("winners", "losers")}
    built = await client.post(url, json=seeding, headers=bracket.staff.headers)
    assert built.status_code == 200, built.text
    page: dict[str, Any] = built.json()
    return page


async def play_ready_matches(
    client: httpx.AsyncClient, bracket: ListedBracket
) -> AsyncIterator[dict[str, Any]]:
    """Awards each ready match to its first side until none is left, with the page after each."""

    page = await event_page(client, bracket.public_id, bracket.staff)
    while ready := [c for c, m in page["bracket"]["matches"].items() if m["state"] == "ready"]:
        page = await rule(client, bracket.public_id, ready[0], A_WINS, bracket.staff)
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

    draft, published = await seed_and_publish(
        client, bracket.public_id, bracket.seeds, bracket.staff
    )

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
        built = (await build_playoff(client, bracket))["bracket"]["built"]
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
    await seed_and_publish(client, bracket.public_id, bracket.seeds, bracket.staff)
    waiting = await event_page(client, bracket.public_id)

    forfeit = {"action": "award", "scoreA": 0, "scoreB": 2, "forfeit": True}
    await rule(client, bracket.public_id, "r0m1", forfeit, bracket.staff)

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
    await seed_and_publish(client, bracket.public_id, bracket.seeds, bracket.staff)

    # Round 1 of 3 entrants: seed 1 sits out.
    page = await rule(client, bracket.public_id, "rr0m1", A_WINS, bracket.staff)

    assert page["bracket"]["built"]["standings"] == [
        {"id": second, "seed": 1, "played": 1, "wins": 1, "losses": 0, "diff": 2},
        {"id": first, "seed": 0, "played": 0, "wins": 0, "losses": 0, "diff": 0},
        {"id": third, "seed": 2, "played": 1, "wins": 0, "losses": 1, "diff": -2},
    ]


async def test_groups_have_their_entrants_and_standings(client: httpx.AsyncClient):
    bracket = await listed_bracket(client, "groups_double_elim", 6)
    # Snake order: group A is seeds 1, 4 and 5.
    first, _, _, fourth, fifth, _ = bracket.seeds
    await seed_and_publish(client, bracket.public_id, bracket.seeds, bracket.staff)

    page = await rule(client, bracket.public_id, "g0r0m1", A_WINS, bracket.staff)

    group = page["bracket"]["built"]["groups"][0]
    assert set(group) == {"name", "entrants", "rounds", "standings"}
    assert (group["name"], group["entrants"]) == ("A", [first, fourth, fifth])
    assert group["standings"] == [
        {"id": fourth, "place": 1, "played": 1, "wins": 1, "losses": 0, "diff": 2, "tied": False},
        {"id": first, "place": 2, "played": 0, "wins": 0, "losses": 0, "diff": 0, "tied": False},
        {"id": fifth, "place": 3, "played": 1, "wins": 0, "losses": 1, "diff": -2, "tied": False},
    ]


# ---- what each viewer gets -------------------------------------------------------


async def live_event(client: httpx.AsyncClient) -> tuple[HostedEvent, list[Entry]]:
    """A hosted event in play: r0m0 is the 1st against the 4th entry, r0m1 the 2nd and 3rd."""

    event = await create_event(team_size=2)
    entries = [await add_entry(event, await create_team(players=2)) for _ in range(4)]
    await seed_and_publish(client, event.public_id, [str(e.id) for e in entries], event.host)
    return event, entries


async def add_event_admin(client: httpx.AsyncClient, event: HostedEvent) -> Account:
    admin = await create_account()
    invited = await client.post(
        f"/brackets/{event.public_id}/admins",
        json={"profile": admin.profile_public_id},
        headers=event.host.headers,
    )
    assert invited.status_code == 200, invited.text
    accepted = await client.post(
        f"/brackets/admin-invites/{invited.json()['admins'][0]['id']}",
        json={"accept": True},
        headers=admin.headers,
    )
    assert accepted.status_code == 200, accepted.text
    return admin


async def test_reports_and_the_chat_link_reach_only_managers_and_the_matchs_sides(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client)
    admin = await add_event_admin(client, event)
    reporter, other_side = entries[0], entries[3]
    reported = await client.post(
        f"/brackets/{event.public_id}/matches/r0m0/reports",
        json={"scoreA": 2, "scoreB": 1},
        headers=reporter.team.captain.headers,
    )
    assert reported.status_code == 200, reported.text

    async def match_seen_by(account: Account | None) -> dict[str, Any]:
        page = await event_page(client, event.public_id, account)
        match: dict[str, Any] = page["bracket"]["matches"]["r0m0"]
        return match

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
    private = {
        "chatId": ANY,
        "reports": {str(reporter.id): {"scoreA": 2, "scoreB": 1, "at": ANY}},
    }
    may_act = {"canAct": True, "canReport": True}
    assert await match_seen_by(None) == public
    assert await match_seen_by(await create_account()) == public
    assert await match_seen_by(entries[1].team.captain) == public
    chats = set()
    for account, expected in (
        (event.host, public | private),
        (admin, public | private),
        (reporter.team.captain, public | private | may_act),
        (other_side.team.players[1], public | private | may_act),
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
        assert response.status_code == 200, response.text
        return response.json()["events"][0]["viewerMatch"]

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
    url = f"/brackets/{event.public_id}/decisions"
    await rule(client, event.public_id, "r0m0", A_WINS | {"forfeit": True}, event.host)
    made = await client.get(url, headers=event.host.headers)
    assert made.status_code == 200, made.text
    reverted = await client.post(f"{url}/{made.json()[0]['id']}/revert", headers=event.host.headers)
    assert reverted.status_code == 200, reverted.text

    decisions = await client.get(url, headers=event.host.headers)

    assert decisions.status_code == 200, decisions.text
    unplayed = {"status": "ready", "scoreA": None, "scoreB": None, "winner": None}
    won = {"status": "complete", "scoreA": 2, "scoreB": 0, "winner": str(entries[0].id)}
    shared = {"id": ANY, "matchId": "r0m0", "by": event.host.username, "at": ANY}
    assert decisions.json() == [
        shared
        | {"action": "revert", "before": won, "after": unplayed}
        | {"reverted": False, "canRevert": False},
        shared
        | {"action": "forfeit", "before": unplayed, "after": won}
        | {"reverted": True, "canRevert": False},
    ]
    assert made.json()[0]["canRevert"] is True


# ---- the API schema --------------------------------------------------------------


async def test_the_api_schema_requires_only_the_keys_that_are_always_sent(
    client: httpx.AsyncClient,
):
    schemas = (await client.get("/openapi.json")).json()["components"]["schemas"]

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
    schemas = (await client.get("/openapi.json")).json()["components"]["schemas"]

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
    schemas = (await client.get("/openapi.json")).json()["components"]["schemas"]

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
