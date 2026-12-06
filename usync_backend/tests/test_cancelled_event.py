from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from app.services.sweeper import sweep_once
from tests.support.accounts import Account, create_staff
from tests.support.hosted_events import (
    HostedEvent,
    add_entry,
    create_event,
    create_team,
    event_balance,
    go_live,
)
from tests.support.money import usync_balance
from tests.support.wallets import WalletBalances, wallet_balances


async def cancel_as_host(client: httpx.AsyncClient, event: HostedEvent) -> httpx.Response:
    return await client.post(f"/brackets/{event.public_id}/cancel", headers=event.host.headers)


async def cancel_as_staff(
    client: httpx.AsyncClient, event: HostedEvent, account: Account
) -> httpx.Response:
    return await client.post(
        f"/admin/events/{event.public_id}/cancel",
        json={"reason": "The host disappeared"},
        headers=account.headers,
    )


async def event_page(client: httpx.AsyncClient, event: HostedEvent) -> dict[str, Any]:
    response = await client.get(f"/brackets/{event.public_id}")
    assert response.status_code == 200, response.text
    return response.json()


async def assert_holds_no_money(event: HostedEvent) -> None:
    assert await event_balance(event, "event_pool") == 0
    assert await event_balance(event, "event_guarantee") == 0
    assert await usync_balance("platform_revenue") == 0


async def assert_kept_as_cancelled(
    client: httpx.AsyncClient, event: HostedEvent, reason: str
) -> None:
    page = await event_page(client, event)
    assert page["stage"] == "cancelled"
    assert page["money"]["cancelReason"] == reason
    assert page["registrationOpen"] is False


async def test_host_cancelling_refunds_every_entry_fee_to_whoever_paid_it(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=2, entry_fee_cents=1250, host_cut_bps=1000)
    paid_for_team, paid_own = await create_team(2), await create_team(2)
    captain, teammate = paid_for_team.players
    mixed, earner = paid_own.players
    await add_entry(event, paid_for_team, pay_mode="team", from_earnings_cents={captain: 900})
    await add_entry(
        event, paid_own, pay_mode="each", from_earnings_cents={mixed: 400, earner: 1250}
    )
    assert await event_balance(event) == 5000

    response = await cancel_as_host(client, event)

    assert response.status_code == 200, response.text
    assert await wallet_balances(client, captain) == WalletBalances(deposited=1600, earnings=900)
    assert await wallet_balances(client, teammate) == WalletBalances()
    assert await wallet_balances(client, mixed) == WalletBalances(deposited=850, earnings=400)
    assert await wallet_balances(client, earner) == WalletBalances(earnings=1250)
    assert await wallet_balances(client, event.host) == WalletBalances()
    await assert_holds_no_money(event)
    await assert_kept_as_cancelled(client, event, "host")


@pytest.mark.parametrize("entry_fee_cents", [None, 1250], ids=["no entry fee", "entry fee"])
async def test_host_cancelling_gets_their_guaranteed_prize_back(
    client: httpx.AsyncClient, entry_fee_cents: int | None
):
    event = await create_event(
        team_size=2,
        entry_fee_cents=entry_fee_cents,
        guarantee_cents=20_000,
        guarantee_from_earnings_cents=7_500,
    )
    team = await create_team(2)
    await add_entry(event, team)
    assert await wallet_balances(client, event.host) == WalletBalances()
    assert await event_balance(event, "event_guarantee") == 20_000

    response = await cancel_as_host(client, event)

    assert response.status_code == 200, response.text
    assert await wallet_balances(client, event.host) == WalletBalances(
        deposited=12_500, earnings=7_500
    )
    refunded = WalletBalances(deposited=2500 if entry_fee_cents else 0)
    assert await wallet_balances(client, team.captain) == refunded
    await assert_holds_no_money(event)
    await assert_kept_as_cancelled(client, event, "host")


async def test_cancelled_event_that_held_money_cant_be_deleted(client: httpx.AsyncClient):
    event = await create_event(team_size=2, entry_fee_cents=1250)
    team = await create_team(2)
    await add_entry(event, team)
    cancelled = await cancel_as_host(client, event)
    assert cancelled.status_code == 200, cancelled.text

    response = await client.delete(f"/brackets/{event.public_id}", headers=event.host.headers)

    assert response.status_code == 409
    assert await wallet_balances(client, team.captain) == WalletBalances(deposited=2500)
    assert await wallet_balances(client, event.host) == WalletBalances()
    await assert_holds_no_money(event)
    await assert_kept_as_cancelled(client, event, "host")


async def test_sweeper_cancels_and_refunds_an_event_with_too_few_entrants(
    client: httpx.AsyncClient,
):
    started = datetime.now(UTC) - timedelta(minutes=1)
    event = await create_event(
        team_size=2,
        entry_fee_cents=1250,
        guarantee_cents=20_000,
        min_entrants=3,
        starts_at=started,
    )
    paid_for_team, paid_own = await create_team(2), await create_team(2)
    await add_entry(event, paid_for_team, pay_mode="team")
    first, second = paid_own.players
    await add_entry(event, paid_own, pay_mode="each", from_earnings_cents={second: 1250})

    await sweep_once()

    assert await wallet_balances(client, paid_for_team.captain) == WalletBalances(deposited=2500)
    assert await wallet_balances(client, first) == WalletBalances(deposited=1250)
    assert await wallet_balances(client, second) == WalletBalances(earnings=1250)
    assert await wallet_balances(client, event.host) == WalletBalances(deposited=20_000)
    await assert_holds_no_money(event)
    await assert_kept_as_cancelled(client, event, "min_entrants")


@pytest.mark.parametrize(
    ("min_entrants", "starts_in"),
    [(2, timedelta(minutes=-1)), (3, timedelta(hours=1))],
    ids=["enough entrants", "not started"],
)
async def test_sweeper_leaves_an_event_that_can_still_go_ahead(
    client: httpx.AsyncClient, min_entrants: int, starts_in: timedelta
):
    event = await create_event(
        team_size=2,
        entry_fee_cents=1250,
        min_entrants=min_entrants,
        starts_at=datetime.now(UTC) + starts_in,
    )
    teams = [await create_team(2), await create_team(2)]
    for team in teams:
        await add_entry(event, team)

    await sweep_once()

    assert (await event_page(client, event))["stage"] == "registration"
    for team in teams:
        assert await wallet_balances(client, team.captain) == WalletBalances()
    assert await event_balance(event) == 5000


async def test_staff_can_cancel_a_live_event_and_repeating_it_changes_nothing(
    client: httpx.AsyncClient,
):
    staff = await create_staff()
    event = await create_event(
        team_size=2,
        entry_fee_cents=1250,
        guarantee_cents=20_000,
        guarantee_from_earnings_cents=7_500,
    )
    teams = [await create_team(2), await create_team(2)]
    await go_live(event, [await add_entry(event, team) for team in teams])

    async def assert_refunded_once() -> None:
        for team in teams:
            assert await wallet_balances(client, team.captain) == WalletBalances(deposited=2500)
        assert await wallet_balances(client, event.host) == WalletBalances(
            deposited=12_500, earnings=7_500
        )
        await assert_holds_no_money(event)
        await assert_kept_as_cancelled(client, event, "admin")

    first = await cancel_as_staff(client, event, staff)
    assert first.status_code == 200, first.text
    await assert_refunded_once()

    second = await cancel_as_staff(client, event, staff)
    assert second.status_code == 200, second.text
    assert second.json() == first.json()
    await assert_refunded_once()

    by_host = await cancel_as_host(client, event)
    assert by_host.status_code == 200, by_host.text
    await assert_refunded_once()


async def test_only_staff_with_money_access_can_cancel_any_event(client: httpx.AsyncClient):
    event = await create_event(team_size=2, entry_fee_cents=1250)
    team = await create_team(2)
    await add_entry(event, team)
    staff_without_money_access = await create_staff(can_manage_money=False)

    for account in (staff_without_money_access, team.captain):
        response = await cancel_as_staff(client, event, account)
        assert response.status_code == 403

    assert (await event_page(client, event))["stage"] == "registration"
    assert await wallet_balances(client, team.captain) == WalletBalances()
    assert await event_balance(event) == 2500
