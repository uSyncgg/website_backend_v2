from datetime import timedelta
from typing import Literal

import httpx
import pytest

from app.services.sweeper import sweep_once
from tests.support.accounts import Account, create_staff
from tests.support.completed_events import (
    add_final,
    complete_event,
    let_time_pass,
    open_event_issue,
    remove_profile,
)
from tests.support.fake_resend import FakeResend
from tests.support.hosted_events import (
    Entry,
    HostedEvent,
    Team,
    add_entry,
    assert_holds_no_money,
    cancel_as_host,
    cancel_as_staff,
    create_event,
    create_team,
    event_balance,
    event_page,
)
from tests.support.money import usync_balance
from tests.support.wallets import WalletBalances, wallet_balances

NOTHING = WalletBalances()


async def enter_teams(event: HostedEvent, count: int) -> list[Entry]:
    return [await add_entry(event, await create_team(event.team_size)) for _ in range(count)]


async def create_completed_event(
    *, standings_age: timedelta = timedelta(hours=24)
) -> tuple[HostedEvent, Team, Team]:
    """
    An entry-funded event for two solo teams, with its winner and runner-up. From its 2000 event
    pool, payout gives uSync 100, the host 190, the winner 1197 and the runner-up 513.
    """

    event = await create_event(
        team_size=1, entry_fee_cents=1000, host_cut_bps=1000, payout_structure=(7000, 3000)
    )
    winner, runner_up = await enter_teams(event, 2)
    await complete_event(event, [winner, runner_up], standings_age=standings_age)
    await add_final(event, winner, runner_up)
    return event, winner.team, runner_up.team


async def check_unpaid(
    client: httpx.AsyncClient, event: HostedEvent, winner: Team, runner_up: Team
) -> None:
    for account in (event.host, winner.captain, runner_up.captain):
        assert await wallet_balances(client, account) == NOTHING
    assert await event_balance(event) == 2000
    assert await usync_balance("platform_revenue") == 0


async def check_paid(
    client: httpx.AsyncClient, event: HostedEvent, winner: Team, runner_up: Team
) -> None:
    assert await wallet_balances(client, event.host) == WalletBalances(earnings=190)
    assert await wallet_balances(client, winner.captain) == WalletBalances(earnings=1197)
    assert await wallet_balances(client, runner_up.captain) == WalletBalances(earnings=513)
    assert await event_balance(event) == 0
    assert await usync_balance("platform_revenue") == 100


async def team_earnings(client: httpx.AsyncClient, team: Team) -> list[int]:
    """What each player has, most first: which one gets a leftover cent doesn't matter."""

    balances = [await wallet_balances(client, player) for player in team.players]
    assert all(balance == WalletBalances(earnings=balance.earnings) for balance in balances)
    return sorted((balance.earnings for balance in balances), reverse=True)


async def rule_final(
    client: httpx.AsyncClient, event: HostedEvent, *, score_a: int, score_b: int
) -> None:
    response = await client.post(
        f"/brackets/{event.public_id}/matches/r0m0/ruling",
        json={"action": "award", "scoreA": score_a, "scoreB": score_b},
        headers=event.host.headers,
    )
    assert response.status_code == 200, response.text


async def notification_types(client: httpx.AsyncClient, account: Account) -> list[str]:
    response = await client.get("/notifications", headers=account.headers)
    assert response.status_code == 200, response.text
    return [notification["type"] for notification in response.json()]


async def test_entry_funded_event_pays_usync_the_host_and_the_placing_players(
    client: httpx.AsyncClient,
):
    event = await create_event(
        team_size=2, entry_fee_cents=1250, host_cut_bps=1000, payout_structure=(6000, 4000)
    )
    entries = await enter_teams(event, 4)
    assert await event_balance(event) == 10000
    await complete_event(event, entries)

    await sweep_once()

    assert await usync_balance("platform_revenue") == 500
    assert await wallet_balances(client, event.host) == WalletBalances(earnings=950)
    assert [await team_earnings(client, entry.team) for entry in entries] == [
        [2565, 2565],
        [1710, 1710],
        [0, 0],
        [0, 0],
    ]
    await assert_holds_no_money(event)


@pytest.mark.parametrize(
    ("entry_fee_cents", "platform_fee_cents", "host_cents"),
    [(1000, 200, 3800), (None, 0, 0)],
    ids=["with an entry fee", "without an entry fee"],
)
async def test_guaranteed_event_pays_the_whole_guarantee_and_the_host_the_event_pool(
    client: httpx.AsyncClient,
    entry_fee_cents: int | None,
    platform_fee_cents: int,
    host_cents: int,
):
    event = await create_event(
        team_size=2,
        entry_fee_cents=entry_fee_cents,
        guarantee_cents=50000,
        payout_structure=(6000, 4000),
    )
    winner, runner_up = await enter_teams(event, 2)
    await complete_event(event, [winner, runner_up])

    await sweep_once()

    assert await usync_balance("platform_revenue") == platform_fee_cents
    assert await wallet_balances(client, event.host) == WalletBalances(earnings=host_cents)
    assert await team_earnings(client, winner.team) == [15000, 15000]
    assert await team_earnings(client, runner_up.team) == [10000, 10000]
    await assert_holds_no_money(event)


async def test_usync_can_set_another_platform_fee_for_an_event(client: httpx.AsyncClient):
    event = await create_event(
        team_size=1, entry_fee_cents=1000, host_cut_bps=1000, platform_fee_bps=250
    )
    winner, runner_up = await enter_teams(event, 2)
    await complete_event(event, [winner, runner_up])

    await sweep_once()

    assert await usync_balance("platform_revenue") == 50
    assert await wallet_balances(client, event.host) == WalletBalances(earnings=195)
    assert await team_earnings(client, winner.team) == [1755]
    await assert_holds_no_money(event)


async def test_entry_funded_payout_that_does_not_divide_evenly_leaves_nothing(
    client: httpx.AsyncClient,
):
    event = await create_event(
        team_size=3, entry_fee_cents=333, host_cut_bps=1250, payout_structure=(5000, 3000, 2000)
    )
    entries = await enter_teams(event, 3)
    assert await event_balance(event) == 2997
    await complete_event(event, entries)

    await sweep_once()

    assert await usync_balance("platform_revenue") == 150
    assert await wallet_balances(client, event.host) == WalletBalances(earnings=356)
    assert [await team_earnings(client, entry.team) for entry in entries] == [
        [416, 415, 415],
        [249, 249, 249],
        [166, 166, 166],
    ]
    await assert_holds_no_money(event)


async def test_guaranteed_payout_that_does_not_divide_evenly_leaves_nothing(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=3, entry_fee_cents=333, guarantee_cents=10000)
    winner, runner_up = await enter_teams(event, 2)
    assert await event_balance(event) == 1998
    await complete_event(event, [winner, runner_up])

    await sweep_once()

    assert await usync_balance("platform_revenue") == 100
    assert await wallet_balances(client, event.host) == WalletBalances(earnings=1898)
    assert await team_earnings(client, winner.team) == [3334, 3333, 3333]
    assert await team_earnings(client, runner_up.team) == [0, 0, 0]
    await assert_holds_no_money(event)


async def test_places_nobody_reached_go_to_the_entrants_who_placed(client: httpx.AsyncClient):
    event = await create_event(
        team_size=1, entry_fee_cents=500, payout_structure=(5000, 3000, 2000)
    )
    winner, runner_up = await enter_teams(event, 2)
    await complete_event(event, [winner, runner_up])

    await sweep_once()

    assert await usync_balance("platform_revenue") == 50
    assert await wallet_balances(client, event.host) == NOTHING
    assert await team_earnings(client, winner.team) == [594]
    assert await team_earnings(client, runner_up.team) == [356]
    await assert_holds_no_money(event)


@pytest.mark.parametrize(
    ("payout_structure", "placements", "earnings"),
    [
        ((5000, 2500, 1500, 1000), [1, 2, 3, 3], [1900, 950, 475, 475]),
        ((6000, 2500, 1500), [1, 2, 3, 3], [2280, 950, 285, 285]),
        ((6000, 4000), [1, 1, 3, 3], [1900, 1900, 0, 0]),
    ],
    ids=["shared 3rd", "shared last paid place", "shared 1st"],
)
async def test_entrants_sharing_a_placement_split_the_places_they_cover(
    client: httpx.AsyncClient,
    payout_structure: tuple[int, ...],
    placements: list[int],
    earnings: list[int],
):
    event = await create_event(team_size=1, entry_fee_cents=1000, payout_structure=payout_structure)
    entries = await enter_teams(event, 4)
    await complete_event(event, entries, placements=placements)

    await sweep_once()

    assert await usync_balance("platform_revenue") == 200
    for entry, cents in zip(entries, earnings, strict=True):
        assert await team_earnings(client, entry.team) == [cents]
    await assert_holds_no_money(event)


async def test_nothing_is_paid_until_the_standings_are_24_hours_old(client: httpx.AsyncClient):
    event, winner, runner_up = await create_completed_event(
        standings_age=timedelta(hours=23, minutes=59)
    )

    await sweep_once()
    await check_unpaid(client, event, winner, runner_up)

    await let_time_pass(event, timedelta(minutes=1))
    await sweep_once()
    await check_paid(client, event, winner, runner_up)


async def test_changing_the_standings_starts_the_24_hours_again(client: httpx.AsyncClient):
    event, old_winner, new_winner = await create_completed_event(standings_age=timedelta(hours=23))

    await rule_final(client, event, score_a=1, score_b=2)
    await let_time_pass(event, timedelta(hours=23, minutes=59))
    await sweep_once()
    await check_unpaid(client, event, new_winner, old_winner)

    await let_time_pass(event, timedelta(minutes=1))
    await sweep_once()
    await check_paid(client, event, new_winner, old_winner)


@pytest.mark.parametrize("claimed", [False, True], ids=["open", "claimed"])
async def test_payout_waits_while_an_event_issue_is_open(client: httpx.AsyncClient, claimed: bool):
    event, winner, runner_up = await create_completed_event()
    issue = f"/brackets/{event.public_id}/issues/{await open_event_issue(event)}"
    if claimed:
        response = await client.post(f"{issue}/claim", headers=event.host.headers)
        assert response.status_code == 200, response.text

    await sweep_once()
    await check_unpaid(client, event, winner, runner_up)

    response = await client.post(f"{issue}/dismiss", headers=event.host.headers)
    assert response.status_code == 200, response.text
    await sweep_once()
    await check_paid(client, event, winner, runner_up)


async def test_running_the_sweeper_again_pays_nothing_more(client: httpx.AsyncClient):
    event, winner, runner_up = await create_completed_event()

    for _ in range(3):
        await sweep_once()

        await check_paid(client, event, winner, runner_up)
        assert await notification_types(client, winner.captain) == ["prize_paid"]
        assert await notification_types(client, event.host) == ["host_payout"]


async def test_if_one_winner_cannot_be_paid_nobody_is_and_usync_is_alerted(
    client: httpx.AsyncClient, fake_resend: FakeResend
):
    event = await create_event(
        team_size=2, entry_fee_cents=1000, host_cut_bps=1000, payout_structure=(7000, 3000)
    )
    winner, runner_up = await enter_teams(event, 2)
    # Older than the other event's standings, so the sweeper reaches this event first.
    await complete_event(event, [winner, runner_up], standings_age=timedelta(hours=25))
    await remove_profile(runner_up.team.players[1])
    other_event, other_winner, other_runner_up = await create_completed_event()

    # Running it again right away mustn't send a second alert.
    for _ in range(2):
        await sweep_once()

    for account in (event.host, *winner.team.players, *runner_up.team.players):
        assert await wallet_balances(client, account) == NOTHING
    assert await event_balance(event) == 4000
    await check_paid(client, other_event, other_winner, other_runner_up)
    [alert] = fake_resend.emails
    assert alert["to"] == ["money-alerts@example.com"]
    assert "Payout held" in alert["subject"]
    assert event.public_id in alert["html"]


@pytest.mark.parametrize("canceller", ["host", "staff"])
async def test_paid_out_event_cannot_be_cancelled(
    client: httpx.AsyncClient, canceller: Literal["host", "staff"]
):
    event, winner, runner_up = await create_completed_event()
    await sweep_once()

    if canceller == "host":
        response = await cancel_as_host(client, event)
    else:
        response = await cancel_as_staff(client, event, await create_staff())

    assert response.status_code == 409
    await check_paid(client, event, winner, runner_up)
    assert (await event_page(client, event))["money"]["cancelledAt"] is None


async def test_a_paid_out_event_shows_as_paid_out_everywhere(client: httpx.AsyncClient):
    event, winner, _ = await create_completed_event()
    await sweep_once()

    page = await event_page(client, event)
    [hosting] = (await client.get("/brackets/hosting", headers=event.host.headers)).json()["events"]
    [entered] = (await client.get("/brackets/entered", headers=winner.captain.headers)).json()[
        "events"
    ]
    [on_profile] = (await client.get(f"/brackets/profile/{event.host.profile_public_id}")).json()[
        "events"
    ]

    assert page["money"]["paidOutAt"] is not None
    for shown in (page, hosting, entered, on_profile):
        assert shown["stage"] == "paid_out"
