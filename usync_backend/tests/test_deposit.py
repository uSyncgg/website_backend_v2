import uuid

import httpx
import pytest

from tests.support.accounts import Account, create_account
from tests.support.fake_stripe import FakeStripe, send_webhook
from tests.support.money import usync_balance


async def start_deposit(
    client: httpx.AsyncClient, account: Account, amount_cents: int
) -> httpx.Response:
    return await client.post(
        "/wallet/deposits",
        json={"amountCents": amount_cents, "idempotencyKey": str(uuid.uuid4())},
        headers=account.headers,
    )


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
