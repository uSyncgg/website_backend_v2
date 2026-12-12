from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core.db import AsyncSessionLocal
from app.models.brackets import BracketMatches
from tests.support.accounts import Account, create_account, create_staff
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
