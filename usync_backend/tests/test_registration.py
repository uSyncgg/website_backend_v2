import asyncio
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from app.models.wallet import Wallets
from tests.support.hosted_events import (
    REGION_QUESTION,
    PayMode,
    add_entries,
    add_entry,
    add_to_team,
    create_event,
    create_team,
    entered_teams,
    event_balance,
    go_live,
    pull_out,
    register,
    shown_entrant,
)
from tests.support.locks import requests_waiting, rows_held
from tests.support.money import fund_wallet
from tests.support.responses import assert_refused
from tests.support.wallets import (
    WalletBalances,
    freeze_wallet,
    hold_pending_withdrawal,
    turn_on_auto_pay,
    wallet_balances,
)


async def test_pay_for_team_takes_every_entry_fee_from_the_captain(client: httpx.AsyncClient):
    event = await create_event(team_size=3, entry_fee_cents=1250)
    team = await create_team(3)
    captain, *teammates = team.players
    await fund_wallet(captain, deposited_cents=5000)
    for teammate in teammates:
        await fund_wallet(teammate, deposited_cents=5000)
        await turn_on_auto_pay(teammate)

    response = await register(client, event, team, "team")

    assert response.status_code == 200, response.text
    assert await entered_teams(client, event) == [team.public_id]
    assert await wallet_balances(client, captain) == WalletBalances(deposited=1250)
    for teammate in teammates:
        assert await wallet_balances(client, teammate) == WalletBalances(deposited=5000)
    assert await event_balance(event) == 3750


async def test_each_pays_own_takes_one_entry_fee_from_every_picked_player(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=2, entry_fee_cents=1250)
    team = await create_team(3)
    captain, teammate, substitute = team.players
    await fund_wallet(captain, deposited_cents=2000)
    await fund_wallet(teammate, earnings_cents=1250)
    await fund_wallet(substitute, deposited_cents=2000)
    for player in (teammate, substitute):
        await turn_on_auto_pay(player)

    response = await register(client, event, team, "each")

    assert response.status_code == 200, response.text
    assert await entered_teams(client, event) == [team.public_id]
    assert await wallet_balances(client, captain) == WalletBalances(deposited=750)
    assert await wallet_balances(client, teammate) == WalletBalances()
    assert await wallet_balances(client, substitute) == WalletBalances(deposited=2000)
    assert await event_balance(event) == 2500


@pytest.mark.parametrize("ran_out", [False, True])
async def test_each_pays_own_is_refused_unless_every_teammate_has_auto_pay_on(
    client: httpx.AsyncClient, ran_out: bool
):
    event = await create_event(team_size=3, entry_fee_cents=1250)
    team = await create_team(3)
    for player in team.players:
        await fund_wallet(player, deposited_cents=2000)
    _, willing, unwilling = team.players
    await turn_on_auto_pay(willing)
    if ran_out:
        await turn_on_auto_pay(unwilling, lasts=timedelta(minutes=-1))

    response = await register(client, event, team, "each")

    assert response.status_code == 409
    assert unwilling.username in response.json()["detail"]
    assert await entered_teams(client, event) == []
    for player in team.players:
        assert await wallet_balances(client, player) == WalletBalances(deposited=2000)
    assert await event_balance(event) == 0


@pytest.mark.parametrize(
    ("pay_mode", "payer_number", "needed_cents"),
    [("team", 0, 2500), ("each", 0, 1250), ("each", 1, 1250)],
    ids=["pay for team", "each pays own, captain", "each pays own, teammate"],
)
@pytest.mark.parametrize("problem", ["short", "frozen"])
async def test_registration_is_refused_if_a_payer_is_short_or_frozen(
    client: httpx.AsyncClient,
    pay_mode: PayMode,
    payer_number: int,
    needed_cents: int,
    problem: str,
):
    event = await create_event(team_size=2, entry_fee_cents=1250)
    team = await create_team(2)
    payer, other = team.players[payer_number], team.players[1 - payer_number]
    for player in team.players:
        await turn_on_auto_pay(player)
    await fund_wallet(other, deposited_cents=5000)
    if problem == "short":
        before = WalletBalances(deposited=needed_cents - 1)
    else:
        await freeze_wallet(payer)
        before = WalletBalances(deposited=-100, earnings=5000)
    await fund_wallet(payer, deposited_cents=before.deposited, earnings_cents=before.earnings)

    response = await register(client, event, team, pay_mode)

    assert response.status_code == 409
    assert await entered_teams(client, event) == []
    assert await wallet_balances(client, payer) == before
    assert await wallet_balances(client, other) == WalletBalances(deposited=5000)
    assert await event_balance(event) == 0


@pytest.mark.parametrize(
    ("deposited_cents", "left"),
    [
        (3000, WalletBalances(deposited=500, earnings=2000)),
        (1000, WalletBalances(deposited=0, earnings=500)),
    ],
    ids=["deposited funds cover it", "earnings cover the rest"],
)
async def test_deposited_funds_are_spent_before_earnings(
    client: httpx.AsyncClient, deposited_cents: int, left: WalletBalances
):
    event = await create_event(team_size=2, entry_fee_cents=1250)
    team = await create_team(2)
    await fund_wallet(team.captain, deposited_cents=deposited_cents, earnings_cents=2000)

    response = await register(client, event, team, "team")

    assert response.status_code == 200, response.text
    assert await wallet_balances(client, team.captain) == left
    assert await event_balance(event) == 2500


@pytest.mark.parametrize(
    ("deposited_cents", "status", "left", "pool_cents"),
    [
        (
            1499,
            409,
            WalletBalances(deposited=1499, earnings=1000, pending_withdrawal=2000),
            0,
        ),
        (1500, 200, WalletBalances(pending_withdrawal=2000), 2500),
    ],
    ids=["refused without it", "left alone"],
)
async def test_pending_withdrawal_is_never_spent(
    client: httpx.AsyncClient,
    deposited_cents: int,
    status: int,
    left: WalletBalances,
    pool_cents: int,
):
    event = await create_event(team_size=2, entry_fee_cents=1250)
    team = await create_team(2)
    await fund_wallet(team.captain, deposited_cents=deposited_cents, earnings_cents=3000)
    await hold_pending_withdrawal(team.captain, 2000)

    response = await register(client, event, team, "team")

    assert response.status_code == status, response.text
    assert await wallet_balances(client, team.captain) == left
    assert await event_balance(event) == pool_cents


async def test_pull_out_refunds_whoever_paid_for_the_team(client: httpx.AsyncClient):
    event = await create_event(team_size=2, entry_fee_cents=1250)
    team = await create_team(2, captains=2)
    payer, other_captain = team.players
    await add_entry(event, team, pay_mode="team", from_earnings_cents={payer: 900})
    assert await wallet_balances(client, payer) == WalletBalances()
    assert await event_balance(event) == 2500

    response = await pull_out(client, event, other_captain)

    assert response.status_code == 200, response.text
    assert await entered_teams(client, event) == []
    assert await wallet_balances(client, payer) == WalletBalances(deposited=1600, earnings=900)
    assert await wallet_balances(client, other_captain) == WalletBalances()
    assert await event_balance(event) == 0


async def test_pull_out_refunds_every_player_who_paid_their_own(client: httpx.AsyncClient):
    event = await create_event(team_size=3, entry_fee_cents=1250)
    team = await create_team(3)
    captain, earner, mixed = team.players
    await add_entry(event, team, pay_mode="each", from_earnings_cents={earner: 1250, mixed: 400})
    assert await event_balance(event) == 3750

    response = await pull_out(client, event, captain)

    assert response.status_code == 200, response.text
    assert await entered_teams(client, event) == []
    assert await wallet_balances(client, captain) == WalletBalances(deposited=1250)
    assert await wallet_balances(client, earner) == WalletBalances(earnings=1250)
    assert await wallet_balances(client, mixed) == WalletBalances(deposited=850, earnings=400)
    assert await event_balance(event) == 0


async def test_pulling_out_twice_refunds_once(client: httpx.AsyncClient):
    event = await create_event(team_size=2, entry_fee_cents=1250)
    team, staying = await create_team(2), await create_team(2)
    await add_entry(event, team)
    # Without another team's money in the event pool, a second refund would have nothing to take.
    await add_entry(event, staying)

    first = await pull_out(client, event, team.captain)
    second = await pull_out(client, event, team.captain)

    assert (first.status_code, second.status_code) == (200, 404)
    assert await entered_teams(client, event) == [staying.public_id]
    assert await wallet_balances(client, team.captain) == WalletBalances(deposited=2500)
    assert await wallet_balances(client, staying.captain) == WalletBalances()
    assert await event_balance(event) == 2500


async def test_pulling_out_of_a_live_event_is_refused(client: httpx.AsyncClient):
    event = await create_event(team_size=2, entry_fee_cents=1250)
    teams = [await create_team(2), await create_team(2)]
    await go_live(event, [await add_entry(event, team) for team in teams])

    response = await pull_out(client, event, teams[0].captain)

    assert response.status_code == 409
    assert await entered_teams(client, event) == [team.public_id for team in teams]
    assert await wallet_balances(client, teams[0].captain) == WalletBalances()
    assert await event_balance(event) == 5000


async def test_two_payments_spending_the_same_money_at_once_only_succeed_once(
    client: httpx.AsyncClient,
):
    # Two events, because registrations for one event already wait for each other.
    events = [await create_event(team_size=2, entry_fee_cents=1250) for _ in range(2)]
    team = await create_team(2)
    await fund_wallet(team.captain, deposited_cents=2500)

    async with rows_held(select(Wallets).where(Wallets.account_id == team.captain.id)):
        payments = [asyncio.create_task(register(client, event, team, "team")) for event in events]
        await requests_waiting(2)
    responses = await asyncio.gather(*payments)

    assert sorted(response.status_code for response in responses) == [200, 409]
    assert await wallet_balances(client, team.captain) == WalletBalances()
    for event, response in zip(events, responses, strict=True):
        entered = response.status_code == 200
        assert await event_balance(event) == (2500 if entered else 0)
        assert await entered_teams(client, event) == ([team.public_id] if entered else [])


async def test_registering_for_a_free_event_moves_no_money(client: httpx.AsyncClient):
    event = await create_event(team_size=2)
    team = await create_team(2)
    for player in team.players:
        await fund_wallet(player, deposited_cents=5000, earnings_cents=1000)
        await turn_on_auto_pay(player)

    response = await register(client, event, team)

    assert response.status_code == 200, response.text
    assert await entered_teams(client, event) == [team.public_id]
    entrant = await shown_entrant(client, event, team)
    assert (entrant["status"], set(entrant["roster"])) == (
        "signed_up",
        {player.username for player in team.players},
    )
    for player in team.players:
        assert await wallet_balances(client, player) == WalletBalances(
            deposited=5000, earnings=1000
        )
    assert await event_balance(event) == 0


# ---- what registration takes -----------------------------------------------------------


@pytest.mark.parametrize(
    ("answers", "detail"),
    [
        ({}, 'Answer "Region".'),
        ({"Region": "Mars"}, 'Pick one of the options for "Region".'),
        ({"Region": "NA", "Shoe": "9"}, "Unexpected sign-up answers: Shoe."),
    ],
    ids=["required question unanswered", "answer isn't an option", "unknown answer"],
)
async def test_registration_is_refused_unless_it_answers_the_hosts_questions(
    client: httpx.AsyncClient, answers: dict[str, str], detail: str
):
    event = await create_event(signup_form={"playerFields": [], "questions": [REGION_QUESTION]})
    team = await create_team(2)

    refused = await register(client, event, team, answers=answers)
    answered = await register(client, event, team, answers={"Region": "NA"})

    assert_refused(refused, 422, detail)
    assert answered.status_code == 200, answered.text


@pytest.mark.parametrize(
    ("picked", "detail"), [(1, "Pick 2 players."), (3, "Pick up to 2 players.")]
)
async def test_registration_takes_exactly_the_team_size_in_picked_players(
    client: httpx.AsyncClient, picked: int, detail: str
):
    event = await create_event(team_size=2)
    team = await create_team(3)

    refused = await register(client, event, team, players=team.players[:picked])

    assert_refused(refused, 422, detail)
    assert await entered_teams(client, event) == []


async def test_registration_is_refused_for_a_player_who_isnt_on_the_team(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=2)
    team, other = await create_team(2), await create_team(2)

    refused = await register(client, event, team, players=[team.captain, other.players[1]])

    assert_refused(refused, 422, f"Pick players who are on {team.name}.")
    assert await entered_teams(client, event) == []


async def test_registration_is_refused_for_a_player_on_another_entrants_roster(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=2)
    entered = await add_entry(event, await create_team(2))
    taken = entered.team.players[1]
    team = await create_team(2)
    await add_to_team(team, taken)

    refused = await register(client, event, team, players=[team.captain, taken])

    assert_refused(refused, 409, f"{taken.username} is already playing in this event.")
    assert await entered_teams(client, event) == [entered.team.public_id]


async def test_registration_is_refused_for_a_team_that_doesnt_play_the_game(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=2)
    team = await create_team(2)
    changed = await client.patch(
        f"/teams/{team.public_id}", json={"games": ["valorant"]}, headers=team.captain.headers
    )
    assert changed.status_code == 200, changed.text

    refused = await register(client, event, team)

    assert_refused(
        refused, 409, f"{team.name} doesn't play Call of Duty. Add it to the team's games to enter."
    )
    assert await entered_teams(client, event) == []


async def test_registration_for_a_full_event_is_refused(client: httpx.AsyncClient):
    event = await create_event(team_size=2, max_entrants=2)
    entered = await add_entries(event, 2)

    refused = await register(client, event, await create_team(2))

    assert_refused(refused, 409, "This event is currently full.")
    assert await entered_teams(client, event) == [entry.team.public_id for entry in entered]
