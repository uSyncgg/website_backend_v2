from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core.db import AsyncSessionLocal
from app.models.brackets import BracketMatches
from tests.support.accounts import Account, create_account, create_staff
from tests.support.hosted_events import create_event
from tests.support.listed_brackets import create_bracket, create_usync_host
from tests.support.passes import Lan, add_tier, create_lan

# Groups + Double Elimination: staff create a listed LAN bracket with a group stage and publish it
# (#160).

GROUPS = {"format": "groups_double_elim", "group_count": 2, "group_best_of": 1}


@dataclass(frozen=True)
class ListedBracket:
    staff: Account
    lan: Lan
    public_id: str

    @property
    def entrants_url(self) -> str:
        return f"/admin/passes/events/{self.lan.event_id}/bracket/entrants"


async def listed_lan(client: httpx.AsyncClient) -> tuple[Account, Lan]:
    staff = await create_staff(can_manage_money=False)
    await create_usync_host()
    lan = await create_lan(name="Basai Crown Series")
    await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=2)
    return staff, lan


async def listed_bracket(client: httpx.AsyncClient, **settings: Any) -> ListedBracket:
    """A listed LAN whose Groups + Double Elimination bracket staff have created."""

    staff, lan = await listed_lan(client)
    created = await create_bracket(client, staff, lan, **(GROUPS | settings))
    assert created.status_code == 201, created.text
    return ListedBracket(staff, lan, created.json()["public_id"])


async def bracket_page(
    client: httpx.AsyncClient, bracket: ListedBracket, account: Account | None = None
) -> dict[str, Any]:
    response = await client.get(
        f"/brackets/{bracket.public_id}", headers=account.headers if account else None
    )
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    return page


async def seeded(client: httpx.AsyncClient, bracket: ListedBracket, count: int) -> list[str]:
    """Adds teams "Team 1".."Team {count}" by hand and saves them as the seeding in that order."""

    for number in range(1, count + 1):
        added = await client.post(
            bracket.entrants_url,
            json={"name": f"Team {number}", "gamertags": [f"Player{number}"]},
            headers=bracket.staff.headers,
        )
        assert added.status_code == 201, added.text
    page = await bracket_page(client, bracket, bracket.staff)
    by_name = {entrant["name"]: entrant["id"] for entrant in page["entrants"]}
    seeds = [by_name[f"Team {number}"] for number in range(1, count + 1)]
    saved = await client.put(
        f"/brackets/{bracket.public_id}/bracket",
        json={"seeds": seeds},
        headers=bracket.staff.headers,
    )
    assert saved.status_code == 200, saved.text
    return seeds


async def publish(client: httpx.AsyncClient, bracket: ListedBracket) -> httpx.Response:
    return await client.post(
        f"/brackets/{bracket.public_id}/bracket/publish", headers=bracket.staff.headers
    )


async def test_staff_create_a_groups_bracket_with_its_group_count_and_group_best_of(
    client: httpx.AsyncClient,
):
    bracket = await listed_bracket(
        client, group_count=3, group_best_of=3, best_of=5, final_best_of=7
    )

    event = await bracket_page(client, bracket)
    assert {
        key: event[key]
        for key in ("format", "formatLabel", "groupCount", "groupBestOf", "bestOf", "finalBestOf")
    } == {
        "format": "groups_double_elim",
        "formatLabel": "Groups + Double Elimination",
        "groupCount": 3,
        "groupBestOf": 3,
        "bestOf": 5,
        "finalBestOf": 7,
    }


@pytest.mark.parametrize(
    "settings",
    [
        {"format": "groups_double_elim", "group_count": None, "group_best_of": 3},
        {"format": "groups_double_elim", "group_count": 2, "group_best_of": None},
        {"format": "groups_double_elim", "group_count": 1, "group_best_of": 3},
        {"format": "groups_double_elim", "group_count": 27, "group_best_of": 3},
        {"format": "groups_double_elim", "group_count": 2, "group_best_of": 2},
        {"format": "groups_double_elim", "group_count": 2, "group_best_of": 11},
        {"format": "double_elim", "group_count": 2, "group_best_of": 3},
        {"format": "single_elim", "group_count": 2},
        {"format": "round_robin", "group_best_of": 3},
    ],
)
async def test_group_settings_are_required_for_the_groups_format_and_rejected_for_the_others(
    client: httpx.AsyncClient, settings: dict[str, Any]
):
    staff, lan = await listed_lan(client)

    created = await create_bracket(client, staff, lan, **settings)

    assert created.status_code == 422, created.text
    page = await client.get(f"/admin/passes/events/{lan.event_id}", headers=staff.headers)
    assert page.json()["bracket"] is None


async def test_the_passes_tab_lists_the_groups_format_among_every_format(
    client: httpx.AsyncClient,
):
    staff, _ = await listed_lan(client)

    formats = await client.get("/admin/passes/bracket-formats", headers=staff.headers)

    assert formats.status_code == 200, formats.text
    assert [(f["key"], f["label"], f["hasFinal"]) for f in formats.json()["formats"]] == [
        ("single_elim", "Single Elimination", True),
        ("double_elim", "Double Elimination", True),
        ("round_robin", "Round Robin", False),
        ("swiss", "Swiss", False),
        ("groups_double_elim", "Groups + Double Elimination", True),
    ]


async def test_only_staff_can_list_the_passes_tab_formats(client: httpx.AsyncClient):
    player = await create_account()

    assert (await client.get("/admin/passes/bracket-formats")).status_code == 401
    assert (
        await client.get("/admin/passes/bracket-formats", headers=player.headers)
    ).status_code == 403


@pytest.mark.parametrize(
    ("entrant_count", "group_count", "reason"),
    [(7, 2, "divide evenly"), (6, 3, "at least 3"), (8, 4, "at least 3")],
)
async def test_publishing_is_refused_unless_groups_are_even_with_at_least_3_entrants_each(
    client: httpx.AsyncClient, entrant_count: int, group_count: int, reason: str
):
    bracket = await listed_bracket(client, group_count=group_count)
    await seeded(client, bracket, entrant_count)

    refused = await publish(client, bracket)

    assert refused.status_code == 409, refused.text
    assert reason in refused.json()["detail"]
    page = await bracket_page(client, bracket, bracket.staff)
    assert page["bracket"]["status"] == "draft"


@pytest.mark.parametrize(("entrant_count", "group_count"), [(6, 2), (9, 3), (12, 4)])
async def test_publishing_allows_even_groups_of_at_least_3_including_odd_totals(
    client: httpx.AsyncClient, entrant_count: int, group_count: int
):
    bracket = await listed_bracket(client, group_count=group_count)
    await seeded(client, bracket, entrant_count)

    published = await publish(client, bracket)

    assert published.status_code == 200, published.text
    assert published.json()["bracket"]["status"] == "published"


def group_matches(group: dict[str, Any]) -> list[dict[str, Any]]:
    return [match for matches in group["rounds"] for match in matches]


async def test_publishing_places_seeds_into_groups_by_snake_order_with_group_matches(
    client: httpx.AsyncClient,
):
    bracket = await listed_bracket(client, group_count=2, group_best_of=3, best_of=5)
    seeds = await seeded(client, bracket, 8)

    published = await publish(client, bracket)

    assert published.status_code == 200, published.text
    groups = published.json()["bracket"]["built"]["groups"]
    assert [(group["name"], group["entrants"]) for group in groups] == [
        ("A", [seeds[0], seeds[3], seeds[4], seeds[7]]),
        ("B", [seeds[1], seeds[2], seeds[5], seeds[6]]),
    ]
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(select(BracketMatches.stage, BracketMatches.best_of))).all()
    assert len(rows) == 12
    assert set(rows) == {("group", 3)}
    assert {match["bestOf"] for group in groups for match in group_matches(group)} == {3}


@pytest.mark.parametrize(("entrant_count", "group_count"), [(8, 2), (9, 3), (10, 2)])
async def test_every_entrant_plays_every_other_entrant_in_its_group_once(
    client: httpx.AsyncClient, entrant_count: int, group_count: int
):
    bracket = await listed_bracket(client, group_count=group_count)
    await seeded(client, bracket, entrant_count)
    published = await publish(client, bracket)

    groups = published.json()["bracket"]["built"]["groups"]
    assert len(groups) == group_count
    for group in groups:
        entrants = group["entrants"]
        pairs = [frozenset((match["a"], match["b"])) for match in group_matches(group)]
        everyone_once = {frozenset((a, b)) for a in entrants for b in entrants if a != b}
        assert sorted(pairs, key=sorted) == sorted(everyone_once, key=sorted)
        for matches in group["rounds"]:
            playing = [side for match in matches for side in (match["a"], match["b"])]
            assert len(playing) == len(set(playing))
            # An odd-sized group has one entrant sitting out each round.
            assert len(playing) == len(entrants) - len(entrants) % 2
        assert all(match["status"] == "ready" for match in group_matches(group))


async def test_visitors_see_each_group_with_its_entrants_names_and_gamertags_without_logging_in(
    client: httpx.AsyncClient,
):
    bracket = await listed_bracket(client, group_count=2)
    seeds = await seeded(client, bracket, 6)
    await publish(client, bracket)

    page = await bracket_page(client, bracket)

    groups = page["bracket"]["built"]["groups"]
    assert [(group["name"], group["entrants"]) for group in groups] == [
        ("A", [seeds[0], seeds[3], seeds[4]]),
        ("B", [seeds[1], seeds[2], seeds[5]]),
    ]
    names = {entrant["id"]: (entrant["name"], entrant["gamertags"]) for entrant in page["entrants"]}
    assert [names[entrant] for entrant in groups[0]["entrants"]] == [
        ("Team 1", ["Player1"]),
        ("Team 4", ["Player4"]),
        ("Team 5", ["Player5"]),
    ]
    assert len(group_matches(groups[0])) == 3


async def test_the_draft_shows_the_group_assignment_even_when_entrants_dont_divide_evenly(
    client: httpx.AsyncClient,
):
    bracket = await listed_bracket(client, group_count=2)
    seeds = await seeded(client, bracket, 7)

    page = await bracket_page(client, bracket, bracket.staff)

    assert page["bracket"]["status"] == "draft"
    assert [group["entrants"] for group in page["bracket"]["built"]["groups"]] == [
        [seeds[0], seeds[3], seeds[4]],
        [seeds[1], seeds[2], seeds[5], seeds[6]],
    ]


async def test_reseeding_the_draft_returns_the_groups_of_the_new_seed_order(
    client: httpx.AsyncClient,
):
    bracket = await listed_bracket(client, group_count=3)
    seeds = await seeded(client, bracket, 9)
    reshuffled = seeds[::-1]

    saved = await client.put(
        f"/brackets/{bracket.public_id}/bracket",
        json={"seeds": reshuffled},
        headers=bracket.staff.headers,
    )

    assert saved.status_code == 200, saved.text
    groups = saved.json()["bracket"]["built"]["groups"]
    # Snake order over Team 9 .. Team 1: 9 A, 8 B, 7 C, 6 C, 5 B, 4 A, 3 A, 2 B, 1 C.
    assert [(group["name"], group["entrants"]) for group in groups] == [
        ("A", [seeds[8], seeds[3], seeds[2]]),
        ("B", [seeds[7], seeds[4], seeds[1]]),
        ("C", [seeds[6], seeds[5], seeds[0]]),
    ]
    page = await bracket_page(client, bracket, bracket.staff)
    assert page["bracket"]["built"]["groups"] == groups


@pytest.mark.parametrize(
    ("group_count", "sizes"),
    [(3, [2, 2, 2]), (4, [1, 1, 2, 2]), (8, [1, 1, 1, 1, 1, 1, 0, 0])],
)
async def test_the_draft_shows_groups_too_small_to_publish_without_failing(
    client: httpx.AsyncClient, group_count: int, sizes: list[int]
):
    bracket = await listed_bracket(client, group_count=group_count)
    await seeded(client, bracket, 6)

    page = await bracket_page(client, bracket, bracket.staff)

    groups = page["bracket"]["built"]["groups"]
    assert [len(group["entrants"]) for group in groups] == sizes
    assert [group["name"] for group in groups] == [chr(ord("A") + i) for i in range(group_count)]


async def test_finishing_the_group_stage_doesnt_complete_the_bracket(client: httpx.AsyncClient):
    bracket = await listed_bracket(client, group_count=2, group_best_of=1)
    await seeded(client, bracket, 6)
    await publish(client, bracket)

    page = await bracket_page(client, bracket, bracket.staff)
    for code, match in page["bracket"]["matches"].items():
        assert match["state"] == "ready"
        awarded = await client.post(
            f"/brackets/{bracket.public_id}/matches/{code}/ruling",
            json={"action": "award", "scoreA": 1, "scoreB": 0},
            headers=bracket.staff.headers,
        )
        assert awarded.status_code == 200, awarded.text

    page = await bracket_page(client, bracket, bracket.staff)
    assert len(page["bracket"]["matches"]) == 6
    assert all(match["state"] == "complete" for match in page["bracket"]["matches"].values())
    assert page["bracket"]["status"] == "published"
    assert page["standings"] == []
    assert page["bracket"]["built"]["placements"] is None


# Playing the group stage: staff rulings, forfeits included, and each group's standings (#161).


async def groups_in_play(
    client: httpx.AsyncClient, entrant_count: int
) -> tuple[ListedBracket, dict[str, str]]:
    """A published bracket of 2 groups with Bo3 group matches; returns the team ids by name."""

    bracket = await listed_bracket(client, group_count=2, group_best_of=3)
    seeds = await seeded(client, bracket, entrant_count)
    published = await publish(client, bracket)
    assert published.status_code == 200, published.text
    return bracket, {f"Team {number}": seed for number, seed in enumerate(seeds, start=1)}


async def award(
    client: httpx.AsyncClient,
    bracket: ListedBracket,
    winner: str,
    loser: str,
    score: tuple[int, int],
    forfeit: bool = False,
) -> None:
    """Staff award the group match between two entrants: `score` is (winner's maps, loser's)."""

    page = await bracket_page(client, bracket, bracket.staff)
    match = next(
        match
        for group in page["bracket"]["built"]["groups"]
        for match in group_matches(group)
        if {match["a"], match["b"]} == {winner, loser}
    )
    won, lost = score
    score_a, score_b = (won, lost) if match["a"] == winner else (lost, won)
    awarded = await client.post(
        f"/brackets/{bracket.public_id}/matches/{match['id']}/ruling",
        json={"action": "award", "scoreA": score_a, "scoreB": score_b, "forfeit": forfeit},
        headers=bracket.staff.headers,
    )
    assert awarded.status_code == 200, awarded.text


async def group_a_standings(
    client: httpx.AsyncClient, bracket: ListedBracket, teams: dict[str, str]
) -> list[tuple[str, int, int, int, int, bool]]:
    """Group A's standings as seen by a visitor: (team, place, wins, losses, map diff, tied)."""

    names = {team_id: name for name, team_id in teams.items()}
    page = await bracket_page(client, bracket)
    group = page["bracket"]["built"]["groups"][0]
    return [
        (names[row["id"]], row["place"], row["wins"], row["losses"], row["diff"], row["tied"])
        for row in group["standings"]
    ]


async def test_group_standings_rank_by_wins_with_record_and_map_diff_as_results_come_in(
    client: httpx.AsyncClient,
):
    # Group A is Team 1, Team 4, Team 5.
    bracket, teams = await groups_in_play(client, 6)
    await award(client, bracket, teams["Team 5"], teams["Team 1"], (2, 1))
    await award(client, bracket, teams["Team 5"], teams["Team 4"], (2, 0))
    await award(client, bracket, teams["Team 1"], teams["Team 4"], (2, 1))

    assert await group_a_standings(client, bracket, teams) == [
        ("Team 5", 1, 2, 0, 3, False),
        ("Team 1", 2, 1, 1, 0, False),
        ("Team 4", 3, 0, 2, -3, False),
    ]
    page = await bracket_page(client, bracket)
    played = page["bracket"]["built"]["groups"][0]["standings"]
    assert [row["played"] for row in played] == [2, 2, 2]


async def test_two_entrants_tied_on_wins_are_split_by_head_to_head_before_map_diff(
    client: httpx.AsyncClient,
):
    # Group A is Team 1, Team 4, Team 5, Team 8.
    bracket, teams = await groups_in_play(client, 8)
    await award(client, bracket, teams["Team 1"], teams["Team 4"], (2, 0))
    await award(client, bracket, teams["Team 1"], teams["Team 8"], (2, 0))
    await award(client, bracket, teams["Team 5"], teams["Team 1"], (2, 1))
    await award(client, bracket, teams["Team 5"], teams["Team 8"], (2, 1))
    await award(client, bracket, teams["Team 4"], teams["Team 5"], (2, 0))
    await award(client, bracket, teams["Team 8"], teams["Team 4"], (2, 0))

    # Team 1 has the better map diff (+3 to 0), but Team 5 beat it.
    assert await group_a_standings(client, bracket, teams) == [
        ("Team 5", 1, 2, 1, 0, False),
        ("Team 1", 2, 2, 1, 3, False),
        ("Team 8", 3, 1, 2, -1, False),
        ("Team 4", 4, 1, 2, -2, False),
    ]


async def test_three_entrants_tied_on_wins_skip_head_to_head_and_go_by_map_diff(
    client: httpx.AsyncClient,
):
    bracket, teams = await groups_in_play(client, 6)
    await award(client, bracket, teams["Team 1"], teams["Team 4"], (2, 0))
    await award(client, bracket, teams["Team 4"], teams["Team 5"], (2, 1))
    await award(client, bracket, teams["Team 5"], teams["Team 1"], (2, 1))

    # Team 5 beat Team 1, but with three tied only map diff counts.
    assert await group_a_standings(client, bracket, teams) == [
        ("Team 1", 1, 1, 1, 1, False),
        ("Team 5", 2, 1, 1, 0, False),
        ("Team 4", 3, 1, 1, -1, False),
    ]


async def test_a_tie_the_tiebreakers_cant_break_is_flagged_and_shares_its_place(
    client: httpx.AsyncClient,
):
    bracket, teams = await groups_in_play(client, 6)
    await award(client, bracket, teams["Team 1"], teams["Team 4"], (2, 1))
    await award(client, bracket, teams["Team 4"], teams["Team 5"], (2, 1))
    await award(client, bracket, teams["Team 5"], teams["Team 1"], (2, 1))

    standings = await group_a_standings(client, bracket, teams)

    assert sorted(standings) == [
        ("Team 1", 1, 1, 1, 0, True),
        ("Team 4", 1, 1, 1, 0, True),
        ("Team 5", 1, 1, 1, 0, True),
    ]


async def test_a_two_way_tie_with_no_head_to_head_and_equal_map_diff_is_flagged(
    client: httpx.AsyncClient,
):
    bracket, teams = await groups_in_play(client, 8)
    await award(client, bracket, teams["Team 1"], teams["Team 4"], (2, 0))
    await award(client, bracket, teams["Team 5"], teams["Team 8"], (2, 0))

    standings = await group_a_standings(client, bracket, teams)

    assert sorted(standings[:2]) == [
        ("Team 1", 1, 1, 0, 2, True),
        ("Team 5", 1, 1, 0, 2, True),
    ]
    assert sorted(standings[2:]) == [
        ("Team 4", 3, 0, 1, -2, True),
        ("Team 8", 3, 0, 1, -2, True),
    ]


async def test_an_entrant_that_forfeits_its_remaining_group_matches_finishes_bottom(
    client: httpx.AsyncClient,
):
    bracket, teams = await groups_in_play(client, 8)
    await award(client, bracket, teams["Team 1"], teams["Team 8"], (2, 1))
    # Team 8 drops out: staff award its remaining matches as forfeits.
    await award(client, bracket, teams["Team 4"], teams["Team 8"], (2, 0), forfeit=True)
    await award(client, bracket, teams["Team 5"], teams["Team 8"], (2, 0), forfeit=True)
    await award(client, bracket, teams["Team 4"], teams["Team 1"], (2, 0))
    await award(client, bracket, teams["Team 5"], teams["Team 4"], (2, 1))
    await award(client, bracket, teams["Team 1"], teams["Team 5"], (2, 0))

    standings = await group_a_standings(client, bracket, teams)

    assert standings[-1] == ("Team 8", 4, 0, 3, -5, False)
    page = await bracket_page(client, bracket)
    forfeits = [
        match["forfeit"]
        for match in group_matches(page["bracket"]["built"]["groups"][0])
        if teams["Team 8"] in (match["a"], match["b"])
    ]
    assert sorted(forfeits) == [False, True, True]


# The playoff preview: once every group match has a result, staff see the proposed playoff
# seeding from the final group standings (#163).


def playoff_url(bracket: ListedBracket) -> str:
    return f"/admin/events/{bracket.public_id}/bracket/playoff"


async def playoff_preview(client: httpx.AsyncClient, bracket: ListedBracket) -> httpx.Response:
    return await client.get(playoff_url(bracket), headers=bracket.staff.headers)


async def test_the_playoff_preview_is_refused_while_any_group_match_has_no_result(
    client: httpx.AsyncClient,
):
    bracket, teams = await groups_in_play(client, 6)
    assert (await playoff_preview(client, bracket)).status_code == 409
    # Group A (Team 1, 4, 5) is played; group B still has one match without a result.
    await award(client, bracket, teams["Team 1"], teams["Team 4"], (2, 0))
    await award(client, bracket, teams["Team 1"], teams["Team 5"], (2, 0))
    await award(client, bracket, teams["Team 4"], teams["Team 5"], (2, 0))
    await award(client, bracket, teams["Team 2"], teams["Team 3"], (2, 0))
    await award(client, bracket, teams["Team 2"], teams["Team 6"], (2, 0))

    refused = await playoff_preview(client, bracket)

    assert refused.status_code == 409, refused.text
    assert "every group match" in refused.json()["detail"]


Result = tuple[str, str, tuple[int, int]]


async def finished_groups(
    client: httpx.AsyncClient, entrant_count: int, group_best_of: int, results: list[Result]
) -> tuple[ListedBracket, dict[str, str], dict[str, str]]:
    """
    A published 2-group bracket whose group matches staff awarded as `results`: (winner, loser,
    (winner's maps, loser's)) by team name. Returns the bracket and team ids by name and back.
    """

    bracket = await listed_bracket(client, group_count=2, group_best_of=group_best_of)
    seeds = await seeded(client, bracket, entrant_count)
    published = await publish(client, bracket)
    assert published.status_code == 200, published.text
    teams = {f"Team {number}": seed for number, seed in enumerate(seeds, start=1)}
    for winner, loser, score in results:
        await award(client, bracket, teams[winner], teams[loser], score)
    return bracket, teams, {team_id: name for name, team_id in teams.items()}


async def test_the_playoff_preview_seeds_winners_by_group_place_then_record_then_map_diff(
    client: httpx.AsyncClient,
):
    # Group A is Team 1, 4, 5, 8; group B is Team 2, 3, 6, 7. Best of 5.
    bracket, _, names = await finished_groups(
        client,
        8,
        5,
        [
            ("Team 1", "Team 4", (3, 0)),
            ("Team 1", "Team 5", (3, 0)),
            ("Team 1", "Team 8", (3, 2)),
            ("Team 4", "Team 5", (3, 2)),
            ("Team 4", "Team 8", (3, 2)),
            ("Team 5", "Team 8", (3, 1)),
            ("Team 2", "Team 3", (3, 1)),
            ("Team 2", "Team 6", (3, 0)),
            ("Team 2", "Team 7", (3, 0)),
            ("Team 3", "Team 6", (3, 0)),
            ("Team 7", "Team 3", (3, 2)),
            ("Team 6", "Team 7", (3, 0)),
        ],
    )

    preview = await playoff_preview(client, bracket)

    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert [
        (
            group["name"],
            [(names[row["id"]], row["wins"], row["diff"]) for row in group["standings"]],
        )
        for group in body["groups"]
    ] == [
        ("A", [("Team 1", 3, 7), ("Team 4", 2, -1), ("Team 5", 1, -2), ("Team 8", 0, -4)]),
        ("B", [("Team 2", 3, 8), ("Team 3", 1, 0), ("Team 6", 1, -3), ("Team 7", 1, -5)]),
    ]
    # Winners first (Team 2 above Team 1 on map diff), then second places (Team 4's 2-1 record
    # above Team 3's 1-2, despite its worse map diff), then third places on map diff.
    assert [names[team_id] for team_id in body["winners"]] == [
        "Team 2",
        "Team 1",
        "Team 4",
        "Team 3",
        "Team 5",
        "Team 6",
    ]
    # Each group's bottom entrant, record before map diff: Team 7 (1-2, -5) above Team 8 (0-3, -4).
    assert [names[team_id] for team_id in body["losers"]] == ["Team 7", "Team 8"]
    assert body["ties"] == []


async def test_the_playoff_preview_keeps_same_group_entrants_apart_in_winners_round_1(
    client: httpx.AsyncClient,
):
    # Group A is Team 1, 4, 5; group B is Team 2, 3, 6.
    bracket, _, names = await finished_groups(
        client,
        6,
        3,
        [
            ("Team 1", "Team 4", (2, 0)),
            ("Team 1", "Team 5", (2, 0)),
            ("Team 4", "Team 5", (2, 1)),
            ("Team 2", "Team 3", (2, 1)),
            ("Team 2", "Team 6", (2, 1)),
            ("Team 3", "Team 6", (2, 1)),
        ],
    )

    body = (await playoff_preview(client, bracket)).json()

    # By map diff Team 3 (+0) is the better second place, so strict order (1 v 4, 2 v 3) would
    # replay both group winners' group matches: Team 1 v Team 4 and Team 2 v Team 3.
    assert [names[team_id] for team_id in body["winners"]] == [
        "Team 1",
        "Team 2",
        "Team 4",
        "Team 3",
    ]
    assert [names[team_id] for team_id in body["losers"]] == ["Team 6", "Team 5"]


async def test_the_playoff_preview_flags_entrants_of_different_groups_level_in_their_tier(
    client: httpx.AsyncClient,
):
    # Group A is Team 1, 4, 5; group B is Team 2, 3, 6.
    bracket, teams, names = await finished_groups(
        client,
        6,
        3,
        [
            ("Team 1", "Team 4", (2, 1)),
            ("Team 1", "Team 5", (2, 1)),
            ("Team 4", "Team 5", (2, 1)),
            ("Team 2", "Team 3", (2, 1)),
            ("Team 2", "Team 6", (2, 1)),
            ("Team 3", "Team 6", (2, 0)),
        ],
    )

    body = (await playoff_preview(client, bracket)).json()

    # Both group winners are 2-0 with +2: head-to-head can't apply, as they never met.
    assert body["ties"] == [
        {"entrants": [teams["Team 1"], teams["Team 2"]], "group": None, "place": 1},
    ]
    assert [names[team_id] for team_id in body["winners"]] == [
        "Team 1",
        "Team 2",
        "Team 4",
        "Team 3",
    ]
    assert [names[team_id] for team_id in body["losers"]] == ["Team 5", "Team 6"]


async def test_the_playoff_preview_flags_a_tie_within_a_group_and_seeds_it_in_group_order(
    client: httpx.AsyncClient,
):
    # Group A (Team 1, 4, 5) beat each other in a circle, all 2-1: none can be split.
    bracket, teams, names = await finished_groups(
        client,
        6,
        3,
        [
            ("Team 1", "Team 4", (2, 1)),
            ("Team 4", "Team 5", (2, 1)),
            ("Team 5", "Team 1", (2, 1)),
            ("Team 2", "Team 3", (2, 0)),
            ("Team 2", "Team 6", (2, 0)),
            ("Team 3", "Team 6", (2, 1)),
        ],
    )

    body = (await playoff_preview(client, bracket)).json()

    assert body["ties"] == [
        {
            "entrants": [teams["Team 1"], teams["Team 4"], teams["Team 5"]],
            "group": "A",
            "place": 1,
        },
    ]
    # Until staff settle it, group A goes in group order: Team 1 1st, Team 4 2nd, Team 5 bottom.
    assert [names[team_id] for team_id in body["winners"]] == [
        "Team 2",
        "Team 1",
        "Team 3",
        "Team 4",
    ]
    assert [names[team_id] for team_id in body["losers"]] == ["Team 5", "Team 6"]


async def test_only_staff_can_see_the_playoff_preview(client: httpx.AsyncClient):
    bracket, _ = await groups_in_play(client, 6)
    player = await create_account()

    assert (await client.get(playoff_url(bracket))).status_code == 401
    assert (await client.get(playoff_url(bracket), headers=player.headers)).status_code == 403


async def test_the_playoff_preview_is_only_for_listed_lan_brackets(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    hosted = await create_event(format="groups_double_elim", group_count=2, group_best_of=3)

    preview = await client.get(
        f"/admin/events/{hosted.public_id}/bracket/playoff", headers=staff.headers
    )

    assert preview.status_code == 404, preview.text


# Building the playoff bracket: staff confirm the proposed seeding (settling ties), the double
# elimination bracket is built from it, and staff play it to placements (#164).


async def build_playoff(
    client: httpx.AsyncClient, bracket: ListedBracket, winners: list[str], losers: list[str]
) -> httpx.Response:
    return await client.post(
        playoff_url(bracket),
        json={"winners": winners, "losers": losers},
        headers=bracket.staff.headers,
    )


async def test_staff_build_the_double_elimination_bracket_from_the_confirmed_seeding(
    client: httpx.AsyncClient,
):
    # Group A is Team 1, 4, 5; group B is Team 2, 3, 6 (the keep-apart preview above).
    bracket, teams, _ = await finished_groups(
        client,
        6,
        3,
        [
            ("Team 1", "Team 4", (2, 0)),
            ("Team 1", "Team 5", (2, 0)),
            ("Team 4", "Team 5", (2, 1)),
            ("Team 2", "Team 3", (2, 1)),
            ("Team 2", "Team 6", (2, 1)),
            ("Team 3", "Team 6", (2, 1)),
        ],
    )
    t1, t2, t3, t4, t5, t6 = (teams[f"Team {n}"] for n in range(1, 7))

    built = await build_playoff(client, bracket, [t1, t2, t4, t3], [t6, t5])

    assert built.status_code == 200, built.text
    view = built.json()["bracket"]["built"]
    # Winners round 1: seed 1 v 4, seed 2 v 3.
    assert [(m["a"], m["b"]) for m in view["rounds"][0]] == [(t1, t3), (t2, t4)]
    # Losers round 1: one match per winners round 1 match. Losers seed 1 (Team 6) meets the
    # entrant dropping from the match whose expected loser is the lowest seed (seed 4, Team 3).
    assert [(m["a"], m["b"]) for m in view["losersRounds"][0]] == [(None, t6), (None, t5)]
    # Then a halving round, then the winners round 2 loser drops in, then the grand final.
    assert [len(r) for r in view["losersRounds"]] == [2, 1, 1]
    assert [m["id"] for m in view["grandFinal"]] == ["gf1"]
    # The groups stay, with their final standings.
    assert [g["name"] for g in view["groups"]] == ["A", "B"]
    assert [row["id"] for row in view["groups"][0]["standings"]] == [t1, t4, t5]
