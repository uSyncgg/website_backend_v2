from typing import Any

import httpx
import pytest

from app.models.pass_orders import PassPlayer
from tests.support.passes import SlotsTaken, create_pass, order_pass, slots_taken


async def test_player_info_the_checkout_sends_is_on_the_receipt(client: httpx.AsyncClient):
    lan_pass = await create_pass()
    players: list[PassPlayer] = [
        {"gamertag": "Ace", "socials": {"twitter": "@ace", "age": "18", "over_18": True}},
        {"gamertag": "", "socials": {}},
    ]

    order = await order_pass(client, lan_pass, players=players)

    assert order.status_code == 200, order.text
    receipt = await client.get(f"/pass-orders/{order.json()['pass_order_id']}/receipt")
    assert receipt.json()["player_info"] == players


@pytest.mark.parametrize(
    "player",
    [
        pytest.param("Ace", id="player as text"),
        pytest.param({"gamertag": 7, "socials": {}}, id="gamertag as a number"),
        pytest.param({"gamertag": None, "socials": {}}, id="null gamertag"),
        pytest.param({"gamertag": "Ace", "socials": ["@ace"]}, id="socials as a list"),
        pytest.param({"gamertag": "Ace", "socials": {"age": 18}}, id="social as a number"),
        pytest.param({"gamertag": "Ace", "socials": {"age": 1}}, id="social as 1"),
        pytest.param({"gamertag": "Ace", "socials": {"twitter": {"at": "ace"}}}, id="nested"),
    ],
)
async def test_badly_shaped_player_info_is_refused_and_takes_no_slot(
    client: httpx.AsyncClient, player: Any
):
    lan_pass = await create_pass(shared_capacity=10)
    buyer = "buyer@example.com"

    refused = await order_pass(client, lan_pass, email=buyer, players=[player])

    assert refused.status_code == 422
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=0, shared=0)
    # A stored order would hold the buyer's email, and refuse this one with a 409.
    assert (await order_pass(client, lan_pass, email=buyer)).status_code == 200
