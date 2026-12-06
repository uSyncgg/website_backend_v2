import asyncio
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update

from app.core.db import AsyncSessionLocal
from app.models.wallet import Deposits
from app.services.wallet import expire_stale_deposits
from main import app
from tests.support.accounts import Account, create_account
from tests.support.fake_stripe import FakeStripe, send_webhook
from tests.support.locks import requests_waiting, rows_held
from tests.support.money import fund_wallet, usync_balance


async def start_deposit(
    client: httpx.AsyncClient, account: Account, amount_cents: int, key: str | None = None
) -> httpx.Response:
    return await client.post(
        "/wallet/deposits",
        json={"amountCents": amount_cents, "idempotencyKey": key or str(uuid.uuid4())},
        headers=account.headers,
    )


async def pay(client: httpx.AsyncClient, payment_intent: dict[str, Any]) -> httpx.Response:
    return await send_webhook(
        client, "payment_intent.succeeded", payment_intent | {"status": "succeeded"}
    )


async def make_paid_deposit(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, account: Account, amount_cents: int
) -> dict[str, Any]:
    """Returns the deposit's PaymentIntent."""

    started = await start_deposit(client, account, amount_cents)
    assert started.status_code == 200
    payment_intent = list(fake_stripe.payment_intents.values())[-1]
    assert (await pay(client, payment_intent)).status_code == 200
    return payment_intent


async def spend_deposited_funds(account: Account, cents: int) -> None:
    await fund_wallet(account, deposited_cents=-cents)


async def charge_back(client: httpx.AsyncClient, payment_intent: dict[str, Any]) -> None:
    await _send_chargeback(client, payment_intent, "funds_withdrawn", "needs_response")


async def win_chargeback(client: httpx.AsyncClient, payment_intent: dict[str, Any]) -> None:
    await _send_chargeback(client, payment_intent, "funds_reinstated", "won")


async def _send_chargeback(
    client: httpx.AsyncClient, payment_intent: dict[str, Any], what_happened: str, status: str
) -> None:
    dispute = {
        "id": f"dp_{payment_intent['id']}",
        "object": "dispute",
        "amount": payment_intent["amount"],
        "payment_intent": payment_intent["id"],
        "status": status,
        "metadata": {},
    }
    webhook = await send_webhook(client, f"charge.dispute.{what_happened}", dispute)
    assert webhook.status_code == 200
    assert webhook.json() == {"status": "ok"}


async def make_older(deposit_id: str, age: timedelta) -> None:
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(Deposits)
            .where(Deposits.id == uuid.UUID(deposit_id))
            .values(created_at=Deposits.created_at - age)
        )


async def check_money(
    client: httpx.AsyncClient,
    account: Account,
    *,
    deposited: int,
    revenue: int,
    external: int,
    earnings: int = 0,
    frozen: bool = False,
) -> None:
    wallet = (await client.get("/wallet", headers=account.headers)).json()
    assert (wallet["depositedCents"], wallet["earningsCents"]) == (deposited, earnings)
    assert wallet["frozen"] is frozen
    assert await usync_balance("platform_revenue") == revenue
    assert await usync_balance("external") == external


async def test_deposit_credits_the_wallet_once_stripe_confirms_payment(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()

    started = await start_deposit(client, player, 1000)

    assert started.status_code == 200
    [payment_intent] = fake_stripe.payment_intents.values()
    assert payment_intent["amount"] == 1060
    assert started.json()["clientSecret"] == payment_intent["client_secret"]
    wallet = (await client.get("/wallet", headers=player.headers)).json()
    assert (wallet["depositedCents"], wallet["earningsCents"]) == (0, 0)
    assert await usync_balance("platform_revenue") == 0
    assert await usync_balance("external") == 0

    webhook = await send_webhook(
        client, "payment_intent.succeeded", payment_intent | {"status": "succeeded"}
    )

    assert webhook.status_code == 200
    wallet = (await client.get("/wallet", headers=player.headers)).json()
    assert (wallet["depositedCents"], wallet["earningsCents"]) == (1000, 0)
    assert await usync_balance("platform_revenue") == 60
    assert await usync_balance("external") == -1060


@pytest.mark.parametrize(("amount_cents", "charged_cents"), [(1500, 1575), (2000, 2100)])
async def test_deposit_charges_the_amount_plus_the_deposit_fee(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, amount_cents: int, charged_cents: int
):
    player = await create_account()

    started = await start_deposit(client, player, amount_cents)

    assert started.status_code == 200
    assert started.json()["totalCents"] == charged_cents
    [payment_intent] = fake_stripe.payment_intents.values()
    assert payment_intent["amount"] == charged_cents


async def test_retrying_the_same_deposit_does_not_create_a_second_one(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()
    key = str(uuid.uuid4())

    started = await start_deposit(client, player, 1000, key)
    retried = await start_deposit(client, player, 1000, key)

    assert (started.status_code, retried.status_code) == (200, 200)
    assert retried.json() == started.json()
    [payment_intent] = fake_stripe.payment_intents.values()

    await pay(client, payment_intent)

    await check_money(client, player, deposited=1000, revenue=60, external=-1060)


async def test_failed_payment_leaves_the_wallet_unchanged_until_paid_on_retry(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()
    key = str(uuid.uuid4())
    started = await start_deposit(client, player, 1000, key)
    [payment_intent] = fake_stripe.payment_intents.values()

    failed = await send_webhook(client, "payment_intent.payment_failed", payment_intent)

    assert failed.status_code == 200
    await check_money(client, player, deposited=0, revenue=0, external=0)

    retried = await start_deposit(client, player, 1000, key)
    assert retried.status_code == 200
    assert retried.json()["clientSecret"] == started.json()["clientSecret"]
    await pay(client, payment_intent)

    await check_money(client, player, deposited=1000, revenue=60, external=-1060)


async def test_deposit_under_the_minimum_is_refused(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()

    refused = await start_deposit(client, player, 499)

    assert refused.status_code == 422
    assert refused.json()["detail"] == "The minimum deposit is $5.00."
    assert fake_stripe.payment_intents == {}
    assert (await start_deposit(client, player, 500)).status_code == 200


async def test_deposits_over_the_daily_limit_are_refused(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()
    await make_paid_deposit(client, fake_stripe, player, 40_000)
    # Unpaid deposits count too.
    assert (await start_deposit(client, player, 50_000)).status_code == 200

    refused = await start_deposit(client, player, 10_001)

    assert refused.status_code == 409
    assert "up to $1,000.00 in 24 hours" in refused.json()["detail"]
    assert len(fake_stripe.payment_intents) == 2
    assert (await start_deposit(client, player, 10_000)).status_code == 200


async def test_deposit_over_24_hours_old_does_not_count_towards_the_daily_limit(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()
    started = await start_deposit(client, player, 100_000)
    [payment_intent] = fake_stripe.payment_intents.values()
    await pay(client, payment_intent)
    assert (await start_deposit(client, player, 500)).status_code == 409

    await make_older(started.json()["depositId"], timedelta(hours=25))

    assert (await start_deposit(client, player, 500)).status_code == 200


async def test_webhook_with_a_bad_signature_is_refused(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()
    await start_deposit(client, player, 1000)
    [payment_intent] = fake_stripe.payment_intents.values()

    faked = await send_webhook(
        client,
        "payment_intent.succeeded",
        payment_intent | {"status": "succeeded"},
        secret="whsec_wrong",
    )

    assert faked.status_code == 400
    await check_money(client, player, deposited=0, revenue=0, external=0)


async def test_webhook_for_a_payment_that_is_not_ours_is_ignored(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()
    await start_deposit(client, player, 1000)
    [payment_intent] = fake_stripe.payment_intents.values()

    webhook = await pay(client, payment_intent | {"id": "pi_not_ours"})

    assert webhook.status_code == 200
    assert webhook.json() == {"status": "ignored"}
    await check_money(client, player, deposited=0, revenue=0, external=0)


async def test_repeated_webhook_credits_the_wallet_once(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()
    payment_intent = await make_paid_deposit(client, fake_stripe, player, 1000)

    repeated = await pay(client, payment_intent)

    assert repeated.status_code == 200
    await check_money(client, player, deposited=1000, revenue=60, external=-1060)


async def test_same_webhook_arriving_twice_at_once_credits_the_wallet_once(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()
    started = await start_deposit(client, player, 1000)
    [payment_intent] = fake_stripe.payment_intents.values()

    deposit_id = uuid.UUID(started.json()["depositId"])
    async with rows_held(select(Deposits).where(Deposits.id == deposit_id)):
        payments = [asyncio.create_task(pay(client, payment_intent)) for _ in range(2)]
        await requests_waiting(2)
    webhooks = await asyncio.gather(*payments)

    assert [webhook.status_code for webhook in webhooks] == [200, 200]
    await check_money(client, player, deposited=1000, revenue=60, external=-1060)


async def test_chargeback_takes_the_deposit_out_of_the_wallet_once(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()
    await make_paid_deposit(client, fake_stripe, player, 2000)
    disputed = await make_paid_deposit(client, fake_stripe, player, 1000)
    await check_money(client, player, deposited=3000, revenue=160, external=-3160)

    await charge_back(client, disputed)
    await check_money(client, player, deposited=2000, revenue=100, external=-2100)

    await charge_back(client, disputed)
    await check_money(client, player, deposited=2000, revenue=100, external=-2100)


async def test_chargeback_takes_earnings_once_deposited_funds_run_out(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()
    payment_intent = await make_paid_deposit(client, fake_stripe, player, 1000)
    await spend_deposited_funds(player, 600)
    await fund_wallet(player, earnings_cents=1000)

    await charge_back(client, payment_intent)

    await check_money(client, player, deposited=0, earnings=400, revenue=0, external=-400)


async def test_chargeback_that_takes_the_wallet_below_zero_freezes_it(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()
    payment_intent = await make_paid_deposit(client, fake_stripe, player, 1000)
    await spend_deposited_funds(player, 600)

    await charge_back(client, payment_intent)

    await check_money(client, player, deposited=-600, revenue=0, external=600, frozen=True)


async def test_won_chargeback_restores_the_deposit_once(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()
    payment_intent = await make_paid_deposit(client, fake_stripe, player, 1000)
    await charge_back(client, payment_intent)
    await check_money(client, player, deposited=0, revenue=0, external=0)

    await win_chargeback(client, payment_intent)
    await check_money(client, player, deposited=1000, revenue=60, external=-1060)

    await win_chargeback(client, payment_intent)
    await check_money(client, player, deposited=1000, revenue=60, external=-1060)


async def test_won_chargebacks_unfreeze_the_wallet_once_it_is_back_to_zero(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()
    first = await make_paid_deposit(client, fake_stripe, player, 1000)
    second = await make_paid_deposit(client, fake_stripe, player, 2000)
    await spend_deposited_funds(player, 3000)
    await charge_back(client, first)
    await charge_back(client, second)
    await check_money(client, player, deposited=-3000, revenue=0, external=3000, frozen=True)

    await win_chargeback(client, first)
    await check_money(client, player, deposited=-2000, revenue=60, external=1940, frozen=True)

    await win_chargeback(client, second)
    await check_money(client, player, deposited=0, revenue=160, external=-160)


async def test_sweeper_cancels_an_unpaid_deposit_whose_time_has_run_out(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player = await create_account()
    stale_key, recent_key = str(uuid.uuid4()), str(uuid.uuid4())
    stale = await start_deposit(client, player, 60_000, stale_key)
    recent = await start_deposit(client, player, 40_000, recent_key)
    await make_older(stale.json()["depositId"], timedelta(minutes=31))
    await make_older(recent.json()["depositId"], timedelta(minutes=29))

    await expire_stale_deposits(app.state.stripe)

    statuses = {
        intent["client_secret"]: intent["status"] for intent in fake_stripe.payment_intents.values()
    }
    assert statuses[stale.json()["clientSecret"]] == "canceled"
    assert statuses[recent.json()["clientSecret"]] == "requires_payment_method"
    assert (await start_deposit(client, player, 60_000, stale_key)).status_code == 410
    assert (await start_deposit(client, player, 40_000, recent_key)).status_code == 200
    # It no longer counts towards the daily limit.
    assert (await start_deposit(client, player, 60_000)).status_code == 200
    await check_money(client, player, deposited=0, revenue=0, external=0)
