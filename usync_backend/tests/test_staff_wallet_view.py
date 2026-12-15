import uuid
from unittest.mock import ANY

import httpx

from tests.support.accounts import create_account, create_staff
from tests.support.fake_stripe import FakeStripe, send_webhook

# The API drops any field its response types leave out, without an error. So this checks exactly
# what staff see.


async def test_staff_see_a_wallets_balances_and_deposits(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player, staff = await create_account(), await create_staff()
    started = []
    for amount_cents in (1000, 2000):
        deposit = await client.post(
            "/wallet/deposits",
            json={"amountCents": amount_cents, "idempotencyKey": str(uuid.uuid4())},
            headers=player.headers,
        )
        assert deposit.status_code == 200, deposit.text
        started.append(deposit.json()["depositId"])
    paid, unpaid = fake_stripe.payment_intents.values()
    webhook = await send_webhook(client, "payment_intent.succeeded", paid | {"status": "succeeded"})
    assert webhook.status_code == 200, webhook.text

    wallet = await client.get(
        "/admin/wallets", params={"email": player.email}, headers=staff.headers
    )

    assert wallet.status_code == 200, wallet.text
    assert wallet.json() == {
        "accountId": str(player.id),
        "email": player.email,
        "depositedCents": 1000,
        "earningsCents": 0,
        "totalCents": 1000,
        "pendingWithdrawalCents": 0,
        "frozen": False,
        "frozenAt": None,
        "autoPayUntil": None,
        "deposits": [
            {
                "id": started[1],
                "amountCents": 2000,
                "feeCents": 100,
                "status": "pending",
                "createdAt": ANY,
                "paymentIntent": unpaid["id"],
            },
            {
                "id": started[0],
                "amountCents": 1000,
                "feeCents": 60,
                "status": "succeeded",
                "createdAt": ANY,
                "paymentIntent": paid["id"],
            },
        ],
    }


async def test_the_api_schema_describes_a_wallets_deposits(client: httpx.AsyncClient):
    schemas = (await client.get("/openapi.json")).json()["components"]["schemas"]

    deposits = schemas["AdminWalletOut"]["properties"]["deposits"]
    assert deposits["items"] == {"$ref": "#/components/schemas/AdminDeposit"}
    assert set(schemas["AdminDeposit"]["required"]) == {
        "id",
        "amountCents",
        "feeCents",
        "status",
        "createdAt",
        "paymentIntent",
    }
