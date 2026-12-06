import uuid
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
import pytest
from sqlalchemy import update

from app.core.db import AsyncSessionLocal
from app.models.admin import Admins
from app.models.wallet import Wallets
from tests.support.accounts import Account, create_account
from tests.support.fake_resend import FakeResend
from tests.support.money import fund_wallet, usync_balance

type Decision = Literal["complete", "return"]

DECISIONS: list[Decision] = ["complete", "return"]


async def create_staff(*, can_manage_money: bool = True) -> Account:
    staff = await create_account()
    async with AsyncSessionLocal.begin() as db:
        db.add(Admins(user_id=staff.id, can_manage_money=can_manage_money))
    return staff


async def create_player(*, deposited_cents: int = 0, earnings_cents: int = 0) -> Account:
    player = await create_account()
    await fund_wallet(player, deposited_cents=deposited_cents, earnings_cents=earnings_cents)
    return player


async def freeze_wallet(player: Account, *, owed_cents: int) -> None:
    """Leaves the wallet as a chargeback would: frozen, with its deposited funds below zero."""

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(Wallets)
            .where(Wallets.account_id == player.id)
            .values(frozen_at=datetime.now(UTC))
        )
    await fund_wallet(player, deposited_cents=-owed_cents)


async def request_withdrawal(
    client: httpx.AsyncClient,
    player: Account,
    amount_cents: int | Literal["all"],
    *,
    idempotency_key: str | None = None,
) -> httpx.Response:
    amount = {"all": True} if amount_cents == "all" else {"amountCents": amount_cents}
    return await client.post(
        "/wallet/withdrawals",
        json=amount | {"idempotencyKey": idempotency_key or str(uuid.uuid4())},
        headers=player.headers,
    )


async def start_withdrawal(client: httpx.AsyncClient, player: Account, amount_cents: int) -> None:
    requested = await request_withdrawal(client, player, amount_cents)
    assert requested.status_code == 200


async def withdrawals(
    client: httpx.AsyncClient, staff: Account, status: str
) -> list[dict[str, Any]]:
    response = await client.get(
        "/admin/withdrawals", params={"status": status}, headers=staff.headers
    )
    assert response.status_code == 200
    return response.json()["items"]


async def pending_withdrawal_id(client: httpx.AsyncClient, staff: Account) -> str:
    [withdrawal] = await withdrawals(client, staff, "pending")
    return withdrawal["id"]


async def decide(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    withdrawal_id: str,
    decision: Decision,
    *,
    reason: str = "Wrong payout details",
    reference: str = "payout-1",
) -> httpx.Response:
    body = {"externalReference": reference} if decision == "complete" else {"reason": reason}
    return await client.post(
        f"/admin/withdrawals/{withdrawal_id}/{decision}", json=body, headers=headers
    )


async def assert_wallet(
    client: httpx.AsyncClient,
    player: Account,
    *,
    deposited: int = 0,
    earnings: int = 0,
    pending: int = 0,
    external: int,
) -> None:
    """Checks both sides: the player's wallet, and the money uSync holds outside it."""

    response = await client.get("/wallet", headers=player.headers)
    assert response.status_code == 200
    wallet = response.json()
    assert {
        "deposited": wallet["depositedCents"],
        "earnings": wallet["earningsCents"],
        "pending": wallet["pendingWithdrawalCents"],
        "external": await usync_balance("external"),
        "platform_revenue": await usync_balance("platform_revenue"),
    } == {
        "deposited": deposited,
        "earnings": earnings,
        "pending": pending,
        "external": external,
        "platform_revenue": 0,
    }


# Requesting


async def test_request_moves_the_amount_from_earnings_to_pending_withdrawal(
    client: httpx.AsyncClient, fake_resend: FakeResend
):
    player = await create_player(deposited_cents=700, earnings_cents=2000)

    requested = await request_withdrawal(client, player, 1500)

    assert requested.status_code == 200
    assert requested.json()["earningsCents"] == 500
    assert requested.json()["pendingWithdrawalCents"] == 1500
    await assert_wallet(client, player, deposited=700, earnings=500, pending=1500, external=-2700)
    [alert] = fake_resend.emails
    assert alert["to"] == ["money-alerts@example.com"]
    assert "$15.00" in alert["subject"]


async def test_player_can_withdraw_the_minimum(client: httpx.AsyncClient):
    player = await create_player(earnings_cents=2000)

    requested = await request_withdrawal(client, player, 100)

    assert requested.status_code == 200
    await assert_wallet(client, player, earnings=1900, pending=100, external=-2000)


@pytest.mark.parametrize("earnings_cents", [2000, 42])
async def test_player_can_withdraw_all_their_earnings_even_below_the_minimum(
    client: httpx.AsyncClient, earnings_cents: int
):
    player = await create_player(deposited_cents=700, earnings_cents=earnings_cents)

    requested = await request_withdrawal(client, player, "all")

    assert requested.status_code == 200
    await assert_wallet(
        client, player, deposited=700, pending=earnings_cents, external=-700 - earnings_cents
    )


@pytest.mark.parametrize(
    ("amount_cents", "status_code", "message"),
    [
        pytest.param(2001, 409, "You only have $20.00 in Earnings", id="more than earnings"),
        pytest.param(99, 422, "The minimum withdrawal is $1.00", id="below the minimum"),
    ],
)
async def test_withdrawal_over_earnings_or_under_the_minimum_is_refused(
    client: httpx.AsyncClient, amount_cents: int, status_code: int, message: str
):
    # Deposited funds would cover the larger amount, if they could be withdrawn.
    player = await create_player(deposited_cents=5000, earnings_cents=2000)

    requested = await request_withdrawal(client, player, amount_cents)

    assert requested.status_code == status_code
    assert message in requested.json()["detail"]
    await assert_wallet(client, player, deposited=5000, earnings=2000, external=-7000)


@pytest.mark.parametrize(
    ("amount_cents", "message"),
    [(500, "You only have $0.00 in Earnings"), ("all", "You have no Earnings to withdraw")],
)
async def test_deposited_funds_cannot_be_withdrawn(
    client: httpx.AsyncClient, amount_cents: int | Literal["all"], message: str
):
    player = await create_player(deposited_cents=5000)

    requested = await request_withdrawal(client, player, amount_cents)

    assert requested.status_code == 409
    assert message in requested.json()["detail"]
    await assert_wallet(client, player, deposited=5000, external=-5000)


async def test_retrying_a_pending_request_does_not_withdraw_twice(
    client: httpx.AsyncClient, fake_resend: FakeResend
):
    player = await create_player(earnings_cents=2000)
    key = str(uuid.uuid4())
    await request_withdrawal(client, player, 500, idempotency_key=key)

    retried = await request_withdrawal(client, player, 500, idempotency_key=key)

    assert retried.status_code == 200
    assert retried.json()["pendingWithdrawalCents"] == 500
    await assert_wallet(client, player, earnings=1500, pending=500, external=-2000)
    assert len(fake_resend.emails) == 1


async def test_retrying_a_completed_request_does_not_withdraw_twice(client: httpx.AsyncClient):
    staff = await create_staff()
    player = await create_player(earnings_cents=2000)
    key = str(uuid.uuid4())
    await request_withdrawal(client, player, 500, idempotency_key=key)
    withdrawal_id = await pending_withdrawal_id(client, staff)
    await decide(client, staff.headers, withdrawal_id, "complete")

    retried = await request_withdrawal(client, player, 500, idempotency_key=key)

    assert retried.status_code == 200
    await assert_wallet(client, player, earnings=1500, external=-1500)


async def test_second_request_is_refused_while_one_is_pending(client: httpx.AsyncClient):
    player = await create_player(earnings_cents=2000)
    await start_withdrawal(client, player, 500)

    second = await request_withdrawal(client, player, 500)

    assert second.status_code == 409
    assert "already have a pending withdrawal" in second.json()["detail"]
    await assert_wallet(client, player, earnings=1500, pending=500, external=-2000)


@pytest.mark.parametrize("decision", DECISIONS)
async def test_player_can_withdraw_again_once_staff_have_decided(
    client: httpx.AsyncClient, decision: Decision
):
    staff = await create_staff()
    player = await create_player(earnings_cents=2000)
    await start_withdrawal(client, player, 500)
    await decide(client, staff.headers, await pending_withdrawal_id(client, staff), decision)

    again = await request_withdrawal(client, player, 500)

    assert again.status_code == 200
    assert again.json()["pendingWithdrawalCents"] == 500


@pytest.mark.parametrize("amount_cents", [500, "all"])
async def test_frozen_wallet_cannot_request_a_withdrawal(
    client: httpx.AsyncClient, amount_cents: int | Literal["all"]
):
    player = await create_player(earnings_cents=2000)
    await freeze_wallet(player, owed_cents=300)

    requested = await request_withdrawal(client, player, amount_cents)

    assert requested.status_code == 409
    assert "Your wallet is frozen" in requested.json()["detail"]
    await assert_wallet(client, player, deposited=-300, earnings=2000, external=-1700)


# uSync staff deciding


async def test_completing_takes_the_money_out_of_the_wallet_for_good(client: httpx.AsyncClient):
    staff = await create_staff()
    player = await create_player(deposited_cents=700, earnings_cents=2000)
    await start_withdrawal(client, player, 1500)
    withdrawal_id = await pending_withdrawal_id(client, staff)

    completed = await decide(
        client, staff.headers, withdrawal_id, "complete", reference="payout-42"
    )

    assert completed.status_code == 200
    assert completed.json()["status"] == "completed"
    assert completed.json()["amountCents"] == 1500
    assert completed.json()["externalReference"] == "payout-42"
    await assert_wallet(client, player, deposited=700, earnings=500, external=-1200)
    assert await withdrawals(client, staff, "pending") == []


async def test_returning_puts_the_money_back_in_earnings_and_records_the_reason(
    client: httpx.AsyncClient,
):
    staff = await create_staff()
    player = await create_player(deposited_cents=700, earnings_cents=2000)
    await start_withdrawal(client, player, 1500)
    withdrawal_id = await pending_withdrawal_id(client, staff)

    returned = await decide(
        client, staff.headers, withdrawal_id, "return", reason="No PayPal account found"
    )

    assert returned.status_code == 200
    assert returned.json()["status"] == "returned"
    assert returned.json()["returnReason"] == "No PayPal account found"
    await assert_wallet(client, player, deposited=700, earnings=2000, external=-2700)
    history = (await client.get("/wallet/history", headers=player.headers)).json()["items"]
    assert (history[0]["amountCents"], history[0]["reason"]) == (1500, "No PayPal account found")


async def test_returning_without_a_reason_is_refused(client: httpx.AsyncClient):
    staff = await create_staff()
    player = await create_player(earnings_cents=2000)
    await start_withdrawal(client, player, 1500)
    withdrawal_id = await pending_withdrawal_id(client, staff)

    returned = await decide(client, staff.headers, withdrawal_id, "return", reason="")

    assert returned.status_code == 422
    await assert_wallet(client, player, earnings=500, pending=1500, external=-2000)


async def test_completing_again_changes_nothing(client: httpx.AsyncClient):
    staff = await create_staff()
    player = await create_player(earnings_cents=2000)
    await start_withdrawal(client, player, 1500)
    withdrawal_id = await pending_withdrawal_id(client, staff)
    first = await decide(client, staff.headers, withdrawal_id, "complete", reference="payout-1")

    repeated = await decide(client, staff.headers, withdrawal_id, "complete", reference="payout-2")

    assert repeated.status_code == 200
    assert repeated.json() == first.json()
    assert repeated.json()["externalReference"] == "payout-1"
    await assert_wallet(client, player, earnings=500, external=-500)


async def test_returning_again_changes_nothing(client: httpx.AsyncClient):
    staff = await create_staff()
    player = await create_player(earnings_cents=2000)
    await start_withdrawal(client, player, 1500)
    withdrawal_id = await pending_withdrawal_id(client, staff)
    first = await decide(client, staff.headers, withdrawal_id, "return", reason="First reason")

    repeated = await decide(client, staff.headers, withdrawal_id, "return", reason="Second reason")

    assert repeated.status_code == 200
    assert repeated.json() == first.json()
    assert repeated.json()["returnReason"] == "First reason"
    await assert_wallet(client, player, earnings=2000, external=-2000)


async def test_returning_a_completed_withdrawal_is_refused(client: httpx.AsyncClient):
    staff = await create_staff()
    player = await create_player(earnings_cents=2000)
    await start_withdrawal(client, player, 1500)
    withdrawal_id = await pending_withdrawal_id(client, staff)
    await decide(client, staff.headers, withdrawal_id, "complete")

    returned = await decide(client, staff.headers, withdrawal_id, "return")

    assert returned.status_code == 409
    await assert_wallet(client, player, earnings=500, external=-500)
    [withdrawal] = await withdrawals(client, staff, "completed")
    assert withdrawal["id"] == withdrawal_id


async def test_completing_a_returned_withdrawal_is_refused(client: httpx.AsyncClient):
    staff = await create_staff()
    player = await create_player(earnings_cents=2000)
    await start_withdrawal(client, player, 1500)
    withdrawal_id = await pending_withdrawal_id(client, staff)
    await decide(client, staff.headers, withdrawal_id, "return")

    completed = await decide(client, staff.headers, withdrawal_id, "complete")

    assert completed.status_code == 409
    await assert_wallet(client, player, earnings=2000, external=-2000)
    [withdrawal] = await withdrawals(client, staff, "returned")
    assert withdrawal["id"] == withdrawal_id


async def test_frozen_wallets_withdrawal_can_be_returned_but_not_completed(
    client: httpx.AsyncClient,
):
    staff = await create_staff()
    player = await create_player(earnings_cents=2000)
    await start_withdrawal(client, player, 1500)
    withdrawal_id = await pending_withdrawal_id(client, staff)
    await freeze_wallet(player, owed_cents=300)

    completed = await decide(client, staff.headers, withdrawal_id, "complete")

    assert completed.status_code == 409
    assert "This wallet is frozen" in completed.json()["detail"]
    await assert_wallet(client, player, deposited=-300, earnings=500, pending=1500, external=-1700)

    returned = await decide(client, staff.headers, withdrawal_id, "return")

    assert returned.status_code == 200
    await assert_wallet(client, player, deposited=-300, earnings=2000, external=-1700)


@pytest.mark.parametrize("decision", DECISIONS)
async def test_only_usync_staff_who_manage_money_can_decide(
    client: httpx.AsyncClient, decision: Decision
):
    staff = await create_staff()
    staff_without_money_access = await create_staff(can_manage_money=False)
    host = await create_account("host")
    player = await create_player(earnings_cents=2000)
    await start_withdrawal(client, player, 1500)
    withdrawal_id = await pending_withdrawal_id(client, staff)

    for account in (player, host, staff_without_money_access):
        refused = await decide(client, account.headers, withdrawal_id, decision)
        assert refused.status_code == 403
    logged_out = await decide(client, {}, withdrawal_id, decision)

    assert logged_out.status_code == 401
    await assert_wallet(client, player, earnings=500, pending=1500, external=-2000)
    assert await pending_withdrawal_id(client, staff) == withdrawal_id
