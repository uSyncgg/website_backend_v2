from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from tests.support.accounts import create_staff
from tests.support.fake_stripe import FakeStripe
from tests.support.passes import Lan, add_tier, buy_pass, create_lan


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
