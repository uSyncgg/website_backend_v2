from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.support.accounts import create_staff
from tests.support.fake_stripe import FakeStripe, send_chargeback
from tests.support.passes import (
    Lan,
    add_tier,
    buy_pass,
    create_lan,
    order_up_to_payment,
    order_with_status,
    place_order,
    stripe_confirms_payment,
)


async def pass_orders(client: httpx.AsyncClient, lan: Lan) -> list[dict[str, Any]]:
    staff = await create_staff(can_manage_money=False)
    page = await client.get(f"/admin/passes/events/{lan.event_id}", headers=staff.headers)
    assert page.status_code == 200
    return page.json()["pass_orders"]


async def test_pass_page_shows_everything_the_buyer_entered_and_paid_on_a_paid_pass_order(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    lan = await create_lan()
    team_tier = await add_tier(
        lan,
        tier_name="Team",
        price_cents=4000,
        requires_team=True,
        custom_fields=[{"key": "region", "label": "Region", "type": "text"}],
    )
    order = await buy_pass(
        client,
        fake_stripe,
        team_tier,
        team_name="Basai Esports",
        name="captain",
        email="captain@example.com",
        org_twitter="@basai",
        players=[
            {"gamertag": "Captain", "socials": {"twitter": "@captain"}},
            {"gamertag": "Second", "socials": {}},
        ],
        answers={"region": "NA"},
    )

    [pass_order] = await pass_orders(client, lan)

    paid_at = datetime.fromisoformat(pass_order.pop("paid_at"))
    assert datetime.now(UTC) - paid_at < timedelta(minutes=1)
    assert pass_order == {
        "id": order.id,
        "pass_tier_id": str(team_tier.tier_id),
        "pass_tier": "Team",
        "team_name": "Basai Esports",
        "contact_username": "captain",
        "contact_email": "captain@example.com",
        "org_twitter": "@basai",
        "players": [
            {"gamertag": "Captain", "socials": {"twitter": "@captain"}},
            {"gamertag": "Second", "socials": {}},
        ],
        "custom_field_answers": {"region": "NA"},
        "price_cents": 4000,
        "platform_fee_cents": 200,
        "total_cents": 4200,
        "status": "paid",
        "stripe_payment_intent_id": order.payment_intent["id"],
    }


async def test_a_pass_order_on_a_tier_without_a_team_has_no_team_name_but_its_contact_username(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    lan = await create_lan()
    await buy_pass(client, fake_stripe, await add_tier(lan), name="solo_spectator")

    [pass_order] = await pass_orders(client, lan)

    assert pass_order["team_name"] is None
    assert pass_order["contact_username"] == "solo_spectator"


@pytest.mark.parametrize("status", ["payment_failed", "expired", "canceled", "refunded"])
async def test_pass_page_leaves_out_pass_orders_that_are_not_paid(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, status: str
):
    lan = await create_lan()
    spectator = await add_tier(lan)
    paid = await buy_pass(client, fake_stripe, spectator)
    await order_with_status(client, fake_stripe, spectator, status)

    pass_orders_listed = await pass_orders(client, lan)

    assert [pass_order["id"] for pass_order in pass_orders_listed] == [paid.id]


async def test_pass_page_leaves_out_pending_and_charged_back_pass_orders(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    lan = await create_lan()
    spectator = await add_tier(lan)
    paid = await buy_pass(client, fake_stripe, spectator)
    await place_order(client, spectator)
    await order_up_to_payment(client, fake_stripe, spectator)
    charged_back = await buy_pass(client, fake_stripe, spectator)
    await send_chargeback(client, charged_back.payment_intent)

    pass_orders_listed = await pass_orders(client, lan)

    assert [pass_order["id"] for pass_order in pass_orders_listed] == [paid.id]


async def test_pass_page_lists_paid_pass_orders_newest_paid_first_across_tiers(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    lan = await create_lan()
    spectator = await add_tier(lan, tier_name="Spectator")
    team = await add_tier(lan, tier_name="Team", requires_team=True)
    placed_first = await order_up_to_payment(client, fake_stripe, spectator)
    paid_first = await buy_pass(client, fake_stripe, team, team_name="Early")
    paid_second = await buy_pass(client, fake_stripe, spectator)
    await stripe_confirms_payment(client, placed_first)

    pass_orders_listed = await pass_orders(client, lan)

    assert [pass_order["id"] for pass_order in pass_orders_listed] == [
        placed_first.id,
        paid_second.id,
        paid_first.id,
    ]


async def test_pass_page_only_lists_its_own_events_pass_orders(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    lan = await create_lan()
    other_lan = await create_lan()
    own = await buy_pass(client, fake_stripe, await add_tier(lan))
    await buy_pass(client, fake_stripe, await add_tier(other_lan))

    pass_orders_listed = await pass_orders(client, lan)

    assert [pass_order["id"] for pass_order in pass_orders_listed] == [own.id]


async def pass_orders_with_status(
    client: httpx.AsyncClient, lan: Lan, status: str
) -> list[dict[str, Any]]:
    staff = await create_staff(can_manage_money=False)
    page = await client.get(
        f"/admin/passes/events/{lan.event_id}", params={"status": status}, headers=staff.headers
    )
    assert page.status_code == 200
    return page.json()["pass_orders"]


@pytest.mark.parametrize(
    "status", ["pending", "paid", "payment_failed", "canceled", "expired", "refunded"]
)
async def test_staff_filter_the_pass_page_to_pass_orders_with_one_status(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, status: str
):
    lan = await create_lan()
    spectator = await add_tier(lan)
    orders = {
        each_status: await order_with_status(client, fake_stripe, spectator, each_status)
        for each_status in ["paid", "payment_failed", "canceled", "expired", "refunded"]
    }
    orders["pending"] = await order_up_to_payment(client, fake_stripe, spectator)

    pass_orders_listed = await pass_orders_with_status(client, lan, status)

    assert [(pass_order["id"], pass_order["status"]) for pass_order in pass_orders_listed] == [
        (orders[status].id, status)
    ]


async def test_charged_back_pass_orders_are_listed_under_refunded(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    lan = await create_lan()
    spectator = await add_tier(lan)
    refunded = await order_with_status(client, fake_stripe, spectator, "refunded")
    charged_back = await buy_pass(client, fake_stripe, spectator)
    await send_chargeback(client, charged_back.payment_intent)

    pass_orders_listed = await pass_orders_with_status(client, lan, "refunded")

    assert [pass_order["id"] for pass_order in pass_orders_listed] == [charged_back.id, refunded.id]


@pytest.mark.parametrize("status", ["charged_back", "PAID", ""])
async def test_pass_page_rejects_an_unknown_status(client: httpx.AsyncClient, status: str):
    lan = await create_lan()
    await add_tier(lan)
    staff = await create_staff(can_manage_money=False)

    page = await client.get(
        f"/admin/passes/events/{lan.event_id}", params={"status": status}, headers=staff.headers
    )

    assert page.status_code == 422
