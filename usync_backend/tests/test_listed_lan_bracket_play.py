from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update

from app.core.db import AsyncSessionLocal
from app.models.brackets import BracketEvents, BracketMatches, Brackets, MatchReports
from app.models.wallet import LedgerAccounts, LedgerTransactions
from app.services.sweeper import sweep_once
from tests.support.accounts import Account, create_account, create_staff
from tests.support.fake_stripe import FakeStripe
from tests.support.hosted_events import add_entry, create_event, create_team
from tests.support.listed_brackets import create_bracket, create_usync_host, list_entrants
from tests.support.passes import Lan, Pass, add_tier, buy_pass, create_lan

# uSync staff enter a listed LAN bracket's results with rulings, through to placements (#154).


@dataclass(frozen=True)
class ListedBracket:
    staff: Account
    lan: Lan
    team_pass: Pass
    public_id: str

    @property
    def entrants_url(self) -> str:
        return f"/admin/passes/events/{self.lan.event_id}/bracket/entrants"


async def listed_bracket(client: httpx.AsyncClient, **settings: Any) -> ListedBracket:
    """A listed LAN with a 2-player competitor tier, whose bracket staff have created."""

    staff = await create_staff(can_manage_money=False)
    await create_usync_host()
    lan = await create_lan(name="Basai Crown Series")
    team_pass = await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=2)
    created = await create_bracket(client, staff, lan, **settings)
    assert created.status_code == 201, created.text
    return ListedBracket(staff, lan, team_pass, created.json()["public_id"])


async def bracket_page(
    client: httpx.AsyncClient, bracket: ListedBracket, account: Account | None = None
) -> dict[str, Any]:
    """GET /brackets/{public_id}: the public page, or the manager's view when staff load it."""

    response = await client.get(
        f"/brackets/{bracket.public_id}", headers=account.headers if account else None
    )
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    return page


async def add_entrant(client: httpx.AsyncClient, bracket: ListedBracket, name: str) -> None:
    added = await client.post(
        bracket.entrants_url, json={"name": name, "gamertags": []}, headers=bracket.staff.headers
    )
    assert added.status_code == 201, added.text


async def save_seeds(client: httpx.AsyncClient, bracket: ListedBracket, seeds: list[str]) -> None:
    saved = await client.put(
        f"/brackets/{bracket.public_id}/bracket",
        json={"seeds": seeds},
        headers=bracket.staff.headers,
    )
    assert saved.status_code == 200, saved.text


async def publish(client: httpx.AsyncClient, bracket: ListedBracket) -> httpx.Response:
    return await client.post(
        f"/brackets/{bracket.public_id}/bracket/publish", headers=bracket.staff.headers
    )


async def published(client: httpx.AsyncClient, bracket: ListedBracket, *teams: str) -> list[str]:
    """Adds each team by hand, then staff seed them in that order and publish. Returns the seeds."""

    for team in teams:
        await add_entrant(client, bracket, team)
    page = await bracket_page(client, bracket, bracket.staff)
    by_name = {entrant["name"]: entrant["id"] for entrant in page["entrants"]}
    seeds = [by_name[team] for team in teams]
    await save_seeds(client, bracket, seeds)
    response = await publish(client, bracket)
    assert response.status_code == 200, response.text
    return seeds


async def rule(
    client: httpx.AsyncClient,
    bracket: ListedBracket,
    code: str,
    ruling: dict[str, Any],
    account: Account | None = None,
) -> httpx.Response:
    return await client.post(
        f"/brackets/{bracket.public_id}/matches/{code}/ruling",
        json=ruling,
        headers=(account or bracket.staff).headers,
    )


A_WINS = {"action": "award", "scoreA": 2, "scoreB": 0}
B_WINS = {"action": "award", "scoreA": 0, "scoreB": 2}


async def build_proposed_playoff(client: httpx.AsyncClient, bracket: ListedBracket) -> None:
    """Staff build a finished group stage's playoff bracket with the seeding as proposed."""

    url = f"/admin/events/{bracket.public_id}/bracket/playoff"
    preview = await client.get(url, headers=bracket.staff.headers)
    assert preview.status_code == 200, preview.text
    proposal = preview.json()
    built = await client.post(
        url,
        json={"winners": proposal["winners"], "losers": proposal["losers"]},
        headers=bracket.staff.headers,
    )
    assert built.status_code == 200, built.text


async def play_to_the_end(client: httpx.AsyncClient, bracket: ListedBracket) -> dict[str, Any]:
    """
    Staff award every ready match to its first side until the bracket is complete, building a
    group stage's playoff bracket once nothing else is left to play.
    """

    for _ in range(100):
        page = await bracket_page(client, bracket, bracket.staff)
        if page["bracket"]["status"] == "complete":
            return page
        code = next(
            (code for code, m in page["bracket"]["matches"].items() if m["state"] == "ready"), None
        )
        if code is None:
            await build_proposed_playoff(client, bracket)
            continue
        awarded = await rule(client, bracket, code, A_WINS)
        assert awarded.status_code == 200, awarded.text
    raise AssertionError("The bracket never completed.")


def match_sides(page: dict[str, Any], round_index: int, slot: int) -> tuple[str, str]:
    match = page["bracket"]["built"]["rounds"][round_index][slot]
    return match["a"], match["b"]


async def ledger_rows(bracket: ListedBracket) -> int:
    """Every ledger account and transaction tied to the bracket's event."""

    async with AsyncSessionLocal() as db:
        event_id = select(BracketEvents.id).where(BracketEvents.public_id == bracket.public_id)
        accounts = await db.scalar(
            select(func.count()).where(LedgerAccounts.event_id.in_(event_id))
        )
        transactions = await db.scalar(
            select(func.count()).where(LedgerTransactions.event_id.in_(event_id))
        )
        return (accounts or 0) + (transactions or 0)


async def let_matches_stall(bracket: ListedBracket) -> None:
    """Makes every ready match look like it has waited a day for a result."""

    async with AsyncSessionLocal.begin() as db:
        bracket_ids = (
            select(Brackets.id)
            .join(BracketEvents, BracketEvents.id == Brackets.event_id)
            .where(BracketEvents.public_id == bracket.public_id)
        )
        await db.execute(
            update(BracketMatches)
            .where(BracketMatches.bracket_id.in_(bracket_ids), BracketMatches.status == "ready")
            .values(ready_at=func.now() - timedelta(days=1))
        )


async def leave_an_old_one_sided_report(bracket: ListedBracket, code: str) -> None:
    """A report from one side, 10 minutes old, as if it got in before reports were refused."""

    async with AsyncSessionLocal.begin() as db:
        match = (
            await db.execute(
                select(BracketMatches)
                .join(Brackets, Brackets.id == BracketMatches.bracket_id)
                .join(BracketEvents, BracketEvents.id == Brackets.event_id)
                .where(BracketEvents.public_id == bracket.public_id, BracketMatches.code == code)
            )
        ).scalar_one()
        if match.entry_a_id is None:
            raise AssertionError(f"Match {code} has no first side.")
        db.add(
            MatchReports(
                match_id=match.id,
                entry_id=match.entry_a_id,
                score_a=2,
                score_b=0,
                created_at=func.now() - timedelta(minutes=10),
            )
        )


# ---- rulings move the bracket forward ---------------------------------------------------


async def test_staff_award_forfeit_and_clear_and_the_winners_move_forward(
    client: httpx.AsyncClient,
):
    bracket = await listed_bracket(client)
    alpha, bravo, charlie, delta = await published(
        client, bracket, "Alpha", "Bravo", "Charlie", "Delta"
    )

    awarded = await rule(client, bracket, "r0m0", B_WINS)
    forfeited = await rule(client, bracket, "r0m1", {**A_WINS, "forfeit": True})
    cleared = await rule(client, bracket, "r0m1", {"action": "clear"})
    reawarded = await rule(client, bracket, "r0m1", B_WINS)

    assert [r.status_code for r in (awarded, forfeited, cleared, reawarded)] == [200] * 4
    page = await bracket_page(client, bracket)
    assert match_sides(page, 0, 0) == (alpha, delta)
    assert match_sides(page, 0, 1) == (bravo, charlie)
    assert match_sides(page, 1, 0) == (delta, charlie)
    assert page["bracket"]["matches"]["r1m0"]["state"] == "ready"


async def test_a_forfeit_gives_the_opponent_the_win(client: httpx.AsyncClient):
    bracket = await listed_bracket(client)
    alpha, _, _, delta = await published(client, bracket, "Alpha", "Bravo", "Charlie", "Delta")

    forfeited = await rule(client, bracket, "r0m0", {**B_WINS, "forfeit": True})

    assert forfeited.status_code == 200, forfeited.text
    first = (await bracket_page(client, bracket))["bracket"]["built"]["rounds"][0][0]
    assert (first["winner"], first["loser"], first["forfeit"]) == (delta, alpha, True)


TEAMS = ("Alpha", "Bravo", "Charlie", "Delta")
# Groups + Double Elimination needs 2 groups of 3; its group matches are best of 3 too.
GROUP_STAGE = {"group_count": 2, "group_best_of": 3}


@pytest.mark.parametrize(
    "format_", ["single_elim", "double_elim", "round_robin", "swiss", "groups_double_elim"]
)
async def test_staff_rulings_take_every_format_to_completion_with_placements_on_the_public_page(
    client: httpx.AsyncClient, format_: str
):
    groups = format_ == "groups_double_elim"
    bracket = await listed_bracket(client, format=format_, **(GROUP_STAGE if groups else {}))
    seeds = await published(client, bracket, *TEAMS, *(("Echo", "Foxtrot") if groups else ()))

    await play_to_the_end(client, bracket)

    page = await bracket_page(client, bracket)
    assert page["bracket"]["status"] == "complete"
    standings = page["standings"]
    assert sorted(row["entrantId"] for row in standings) == sorted(seeds)
    assert standings[0]["placement"] == 1
    assert all(row["prizeCents"] is None for row in standings)
    if format_ in ("single_elim", "double_elim"):
        # Every match went to its first side, so the top seed beat everyone.
        assert standings[0]["entrantId"] == seeds[0]
        assert page["bracket"]["built"]["champion"] == seeds[0]
    if groups:
        # Placements come from the double elimination bracket: there too every match went to its
        # first side, so its top winners seed won, and its 6 entrants are 1st to 5th (two 5ths).
        top_seed = page["bracket"]["built"]["rounds"][0][0]["a"]
        assert standings[0]["entrantId"] == top_seed
        assert page["bracket"]["built"]["champion"] == top_seed
        assert [row["placement"] for row in standings] == [1, 2, 3, 4, 5, 5]
        assert page["bracket"]["built"]["placements"][0] == top_seed


async def test_a_completed_bracket_leaves_no_ledger_activity_and_schedules_no_payout(
    client: httpx.AsyncClient,
):
    bracket = await listed_bracket(client)
    await published(client, bracket, "Alpha", "Bravo", "Charlie", "Delta")

    await play_to_the_end(client, bracket)
    await sweep_once()

    page = await bracket_page(client, bracket)
    assert page["bracket"]["status"] == "complete"
    assert page["money"]["payoutDueAt"] is None
    assert page["money"]["paidOutAt"] is None
    assert await ledger_rows(bracket) == 0


async def test_rulings_open_no_match_chats(client: httpx.AsyncClient):
    bracket = await listed_bracket(client)
    await published(client, bracket, "Alpha", "Bravo", "Charlie", "Delta")

    await rule(client, bracket, "r0m0", A_WINS)
    ruled = await rule(client, bracket, "r0m1", A_WINS)

    assert ruled.status_code == 200, ruled.text
    final = ruled.json()["bracket"]["matches"]["r1m0"]
    assert (final["state"], final["chatId"]) == ("ready", None)


@pytest.mark.parametrize("who", ["player", "host"])
async def test_only_staff_rule_on_a_listed_lan_bracket(client: httpx.AsyncClient, who: str):
    bracket = await listed_bracket(client)
    await published(client, bracket, "Alpha", "Bravo")
    outsider = await create_account(who)

    refused = await rule(client, bracket, "r0m0", A_WINS, outsider)

    # The reused hosted endpoint hides events from non-managers (decision 2: 404, not 403).
    assert refused.status_code == 404, refused.text
    page = await bracket_page(client, bracket)
    assert page["bracket"]["matches"]["r0m0"]["state"] == "ready"


async def test_rulings_need_a_login(client: httpx.AsyncClient):
    bracket = await listed_bracket(client)
    await published(client, bracket, "Alpha", "Bravo")

    response = await client.post(f"/brackets/{bracket.public_id}/matches/r0m0/ruling", json=A_WINS)

    assert response.status_code == 401


# ---- nothing else changes results ------------------------------------------------------

SIDE_ENDPOINTS = ["reports", "no-show", "dispute", "chat/join", "call-admin"]


@pytest.mark.parametrize("endpoint", SIDE_ENDPOINTS)
@pytest.mark.parametrize("who", ["staff", "player"])
async def test_side_endpoints_are_refused_for_a_listed_lan_bracket(
    client: httpx.AsyncClient, endpoint: str, who: str
):
    bracket = await listed_bracket(client)
    await published(client, bracket, "Alpha", "Bravo")
    await rule(client, bracket, "r0m0", A_WINS)
    account = bracket.staff if who == "staff" else await create_account()

    response = await client.post(
        f"/brackets/{bracket.public_id}/matches/r0m0/{endpoint}",
        json={"scoreA": 2, "scoreB": 0},
        headers=account.headers,
    )

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == (
        "uSync staff enter this bracket's results, so teams can't report, dispute or chat here."
    )


async def test_a_hosted_event_side_still_reports_its_score(client: httpx.AsyncClient):
    event = await create_event(team_size=2)
    first, second = [await add_entry(event, await create_team(players=2)) for _ in range(2)]
    host = event.host.headers
    url = f"/brackets/{event.public_id}/bracket"
    seeds = [str(first.id), str(second.id)]
    assert (await client.put(url, json={"seeds": seeds}, headers=host)).status_code == 200
    assert (await client.post(f"{url}/publish", headers=host)).status_code == 200

    reported = await client.post(
        f"/brackets/{event.public_id}/matches/r0m0/reports",
        json={"scoreA": 2, "scoreB": 0},
        headers=first.team.captain.headers,
    )

    assert reported.status_code == 200, reported.text
    assert reported.json()["bracket"]["matches"]["r0m0"]["reportedBy"] == [str(first.id)]


async def test_the_background_jobs_raise_no_issues_for_a_listed_lan_bracket(
    client: httpx.AsyncClient,
):
    bracket = await listed_bracket(client)
    await published(client, bracket, "Alpha", "Bravo", "Charlie", "Delta")
    await leave_an_old_one_sided_report(bracket, "r0m0")
    await let_matches_stall(bracket)

    await sweep_once()

    queue = await client.get(f"/brackets/{bracket.public_id}/issues", headers=bracket.staff.headers)
    assert queue.status_code == 200, queue.text
    assert queue.json() == {"open": [], "closed": []}
    page = await bracket_page(client, bracket, bracket.staff)
    assert all(match["issues"] == [] for match in page["bracket"]["matches"].values())


# ---- unpublish --------------------------------------------------------------------------


async def unpublish(
    client: httpx.AsyncClient, bracket: ListedBracket, account: Account | None = None
) -> httpx.Response:
    return await client.delete(
        f"/admin/events/{bracket.public_id}/bracket", headers=(account or bracket.staff).headers
    )


async def staff_pass_page_bracket(
    client: httpx.AsyncClient, bracket: ListedBracket
) -> dict[str, Any]:
    response = await client.get(
        f"/admin/passes/events/{bracket.lan.event_id}", headers=bracket.staff.headers
    )
    assert response.status_code == 200, response.text
    linked: dict[str, Any] = response.json()["bracket"]
    return linked


async def test_staff_unpublish_before_any_result_and_can_change_entrants_and_publish_again(
    client: httpx.AsyncClient,
):
    bracket = await listed_bracket(client)
    await published(client, bracket, "Alpha", "Bravo")

    response = await unpublish(client, bracket)

    assert response.status_code == 204, response.text
    assert await staff_pass_page_bracket(client, bracket) == {
        "public_id": bracket.public_id,
        "status": "draft",
    }
    await add_entrant(client, bracket, "Charlie")
    page = await bracket_page(client, bracket, bracket.staff)
    assert page["bracket"] is None
    await save_seeds(client, bracket, [entrant["id"] for entrant in page["entrants"]])
    assert (await publish(client, bracket)).status_code == 200


async def test_unpublish_is_refused_once_a_match_has_a_result(client: httpx.AsyncClient):
    bracket = await listed_bracket(client)
    await published(client, bracket, "Alpha", "Bravo", "Charlie", "Delta")
    await rule(client, bracket, "r0m0", A_WINS)

    response = await unpublish(client, bracket)

    assert response.status_code == 409, response.text
    assert (await staff_pass_page_bracket(client, bracket))["status"] == "published"


async def test_only_staff_unpublish(client: httpx.AsyncClient):
    bracket = await listed_bracket(client)
    await published(client, bracket, "Alpha", "Bravo")

    response = await unpublish(client, bracket, await create_account())

    assert response.status_code == 403, response.text
    assert (await staff_pass_page_bracket(client, bracket))["status"] == "published"


# ---- the Dec 12 check-in flow, end to end -----------------------------------------------


async def test_check_in_day_from_paid_orders_and_hand_added_teams_to_final_placements(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    for team in ("Alpha", "Bravo", "Charlie"):
        await buy_pass(client, fake_stripe, bracket.team_pass, team_name=team)
    for team in ("Delta", "Echo"):
        await add_entrant(client, bracket, team)
    listed = await list_entrants(client, bracket.staff, bracket.lan)
    no_show = next(entrant for entrant in listed.json()["entrants"] if entrant["name"] == "Bravo")
    excluded = await client.patch(
        f"{bracket.entrants_url}/{no_show['id']}",
        json={"excluded": True},
        headers=bracket.staff.headers,
    )
    assert excluded.status_code == 200, excluded.text

    seeding = await bracket_page(client, bracket, bracket.staff)
    seeds = [entrant["id"] for entrant in reversed(seeding["entrants"])]
    await save_seeds(client, bracket, seeds)
    response = await publish(client, bracket)

    assert response.status_code == 200, response.text
    page = await bracket_page(client, bracket)
    assert page["bracket"]["seeds"] == seeds
    assert no_show["id"] not in seeds
    assert sorted(entrant["name"] for entrant in page["entrants"]) == [
        "Alpha",
        "Charlie",
        "Delta",
        "Echo",
    ]

    await play_to_the_end(client, bracket)
    await sweep_once()

    final = await bracket_page(client, bracket)
    assert final["bracket"]["status"] == "complete"
    assert [row["entrantId"] for row in final["standings"]][:2] == [seeds[0], seeds[1]]
    assert final["standings"][0]["placement"] == 1
    assert final["money"]["payoutDueAt"] is None
    assert await ledger_rows(bracket) == 0
