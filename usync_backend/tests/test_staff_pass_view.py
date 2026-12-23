import uuid
from datetime import date
from typing import Any

import httpx

from tests.support.accounts import Account, create_account, create_staff
from tests.support.fake_stripe import FakeStripe, send_chargeback
from tests.support.passes import (
    add_shared_capacity,
    add_tier,
    age_order,
    buy_pass,
    create_lan,
    deactivate_tier,
    order_with_status,
    place_order,
)


async def pass_events(client: httpx.AsyncClient, staff: Account) -> list[dict[str, Any]]:
    response = await client.get("/admin/passes/events", headers=staff.headers)
    assert response.status_code == 200
    return response.json()["events"]


async def test_passes_tab_lists_a_listed_lan_that_sells_passes_with_its_tier_count(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan(
        name="Basai Crown Series", first_day=date(2030, 12, 12), last_day=date(2030, 12, 14)
    )
    await add_tier(lan, tier_name="Spectator")
    await add_tier(lan, tier_name="Team")

    events = await pass_events(client, staff)

    assert events == [
        {
            "id": str(lan.event_id),
            "name": "Basai Crown Series",
            "date": "December 12 - 14, 2030",
            "path": f"/{lan.slug}",
            "tier_count": 2,
            "total_paid": 0,
            "total_capacity": None,
            "sold_out": False,
        }
    ]


async def test_passes_tab_leaves_out_past_and_passless_listed_lans(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    selling = await create_lan(name="Selling")
    await add_tier(selling)
    past = await create_lan(name="Past", first_day=date(2025, 1, 1))
    await add_tier(past)
    await create_lan(name="No passes")

    events = await pass_events(client, staff)

    assert [event["name"] for event in events] == ["Selling"]


async def test_passes_tab_counts_inactive_pass_tiers(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    await add_tier(lan, tier_name="Early bird", is_active=False)
    await add_tier(lan, tier_name="Regular")

    [event] = await pass_events(client, staff)

    assert event["tier_count"] == 2


async def test_passes_tab_lists_listed_lans_whether_or_not_passes_were_sold(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    staff = await create_staff(can_manage_money=False)
    unsold = await create_lan(name="Unsold")
    await add_tier(unsold)
    sold = await create_lan(name="Sold")
    await buy_pass(client, fake_stripe, await add_tier(sold))

    events = await pass_events(client, staff)

    assert [event["name"] for event in events] == ["Sold", "Unsold"]


async def pass_page(
    client: httpx.AsyncClient, headers: dict[str, str], event_id: uuid.UUID | str
) -> httpx.Response:
    return await client.get(f"/admin/passes/events/{event_id}", headers=headers)


async def test_pass_page_shows_the_event_header(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan(
        name="Basai Crown Series", first_day=date(2026, 12, 12), last_day=date(2026, 12, 14)
    )
    await add_tier(lan)

    page = await pass_page(client, staff.headers, lan.event_id)

    assert page.status_code == 200
    assert page.json()["event"] == {
        "id": str(lan.event_id),
        "name": "Basai Crown Series",
        "date": "December 12 - 14, 2026",
        "path": f"/{lan.slug}",
    }


async def test_pass_page_of_an_unknown_event_or_one_without_pass_tiers_is_not_found(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    passless = await create_lan()

    for event_id in (uuid.uuid4(), passless.event_id):
        page = await pass_page(client, staff.headers, event_id)
        assert page.status_code == 404


async def test_pass_page_still_shows_a_past_listed_lan(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan(name="Last year", first_day=date(2025, 1, 1))
    await add_tier(lan)

    page = await pass_page(client, staff.headers, lan.event_id)

    assert page.status_code == 200
    assert page.json()["event"]["name"] == "Last year"


async def test_only_usync_staff_can_see_the_passes_tab_and_pass_pages(
    client: httpx.AsyncClient,
):
    player = await create_account()
    host = await create_account("host")
    lan = await create_lan()
    await add_tier(lan)

    for account in (player, host):
        passes_tab = await client.get("/admin/passes/events", headers=account.headers)
        assert passes_tab.status_code == 403
        assert (await pass_page(client, account.headers, lan.event_id)).status_code == 403
    logged_out_tab = await client.get("/admin/passes/events")

    assert logged_out_tab.status_code == 401
    assert (await pass_page(client, {}, lan.event_id)).status_code == 401


async def pass_tiers(
    client: httpx.AsyncClient, staff: Account, event_id: uuid.UUID
) -> dict[str, dict[str, Any]]:
    page = await pass_page(client, staff.headers, event_id)
    assert page.status_code == 200
    return {tier["name"]: tier for tier in page.json()["pass_tiers"]}


async def test_pass_tier_counts_paid_and_held_pass_orders_but_not_expired_or_released_ones(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    lan_pass = await add_tier(lan, tier_name="Spectator", capacity=10)
    for status in ("paid", "paid", "payment_failed", "refunded", "expired", "canceled"):
        await order_with_status(client, fake_stripe, lan_pass, status)
    await place_order(client, lan_pass)
    unswept_order = await place_order(client, lan_pass)
    await age_order(unswept_order, minutes=31)

    [tier] = (await pass_tiers(client, staff, lan.event_id)).values()

    assert tier["paid"] == 2
    assert tier["held"] == 2
    assert tier["remaining"] == 6
    assert tier["capacity"] == 10


async def test_passes_tab_totals_count_each_shared_pass_capacity_once_and_skip_inactive_tiers(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    shared_capacity = await add_shared_capacity(lan, 10)
    team = await add_tier(lan, tier_name="Team", capacity=8, shared_capacity_id=shared_capacity)
    await add_tier(lan, tier_name="Team VIP", shared_capacity_id=shared_capacity)
    spectator = await add_tier(lan, tier_name="Spectator", capacity=5)
    early_bird = await add_tier(lan, tier_name="Early bird")
    await buy_pass(client, fake_stripe, team)
    await buy_pass(client, fake_stripe, spectator)
    await buy_pass(client, fake_stripe, spectator)
    await buy_pass(client, fake_stripe, early_bird)
    await deactivate_tier(early_bird)
    await place_order(client, spectator)

    [event] = await pass_events(client, staff)

    assert event["total_paid"] == 4
    assert event["total_capacity"] == 15
    assert event["sold_out"] is False


async def test_passes_tab_total_capacity_is_unlimited_when_an_active_tier_outside_shared_capacity_is(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    await add_tier(lan, tier_name="Team", capacity=8)
    await add_tier(lan, tier_name="Spectator")

    [event] = await pass_events(client, staff)

    assert event["total_capacity"] is None
    assert event["sold_out"] is False


async def test_passes_tab_still_lists_sold_out_events_marked_sold_out(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    staff = await create_staff(can_manage_money=False)
    sold_out_by_tier = await create_lan(name="A: tier sold out, last pass held")
    team = await add_tier(sold_out_by_tier, tier_name="Team", capacity=2)
    await buy_pass(client, fake_stripe, team)
    await place_order(client, team)
    sold_out_by_shared = await create_lan(name="B: shared capacity sold out")
    shared_capacity = await add_shared_capacity(sold_out_by_shared, 1)
    spectator = await add_tier(
        sold_out_by_shared, tier_name="Spectator", shared_capacity_id=shared_capacity
    )
    await add_tier(sold_out_by_shared, tier_name="Early bird", capacity=50, is_active=False)
    await buy_pass(client, fake_stripe, spectator)
    selling = await create_lan(name="C: still selling")
    await add_tier(selling, capacity=2)

    events = await pass_events(client, staff)

    assert [(event["name"], event["sold_out"]) for event in events] == [
        ("A: tier sold out, last pass held", True),
        ("B: shared capacity sold out", True),
        ("C: still selling", False),
    ]


async def test_pass_page_caps_a_tier_by_its_shared_pass_capacity_and_says_so(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    shared_capacity = await add_shared_capacity(lan, 5, name="Team slots")
    team = await add_tier(
        lan, tier_name="Team", price_cents=5000, capacity=4, shared_capacity_id=shared_capacity
    )
    vip = await add_tier(
        lan, tier_name="Team VIP", price_cents=9000, capacity=4, shared_capacity_id=shared_capacity
    )
    await buy_pass(client, fake_stripe, team)
    await buy_pass(client, fake_stripe, team)
    await place_order(client, vip)

    page = await pass_page(client, staff.headers, lan.event_id)

    assert page.json()["shared_pass_capacities"] == [
        {
            "id": str(shared_capacity),
            "name": "Team slots",
            "paid": 2,
            "held": 1,
            "remaining": 2,
            "capacity": 5,
        }
    ]
    assert page.json()["pass_tiers"] == [
        {
            "id": str(team.tier_id),
            "name": "Team",
            "price_cents": 5000,
            "team_size": 1,
            "is_active": True,
            "paid": 2,
            "held": 0,
            "remaining": 2,
            "capacity": 4,
            "limited_by_shared_capacity": False,
            "shared_pass_capacity_id": str(shared_capacity),
            "custom_field_labels": {},
            "player_field_labels": {},
        },
        {
            "id": str(vip.tier_id),
            "name": "Team VIP",
            "price_cents": 9000,
            "team_size": 1,
            "is_active": True,
            "paid": 0,
            "held": 1,
            "remaining": 2,
            "capacity": 4,
            "limited_by_shared_capacity": True,
            "shared_pass_capacity_id": str(shared_capacity),
            "custom_field_labels": {},
            "player_field_labels": {},
        },
    ]


async def test_pass_page_shows_unlimited_tiers_with_no_capacity_or_remaining(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    shared_capacity = await add_shared_capacity(lan, 3)
    await buy_pass(client, fake_stripe, await add_tier(lan, tier_name="Spectator"))
    await add_tier(lan, tier_name="Team", shared_capacity_id=shared_capacity)

    tiers = await pass_tiers(client, staff, lan.event_id)

    assert tiers["Spectator"]["capacity"] is None
    assert tiers["Spectator"]["remaining"] is None
    assert tiers["Spectator"]["limited_by_shared_capacity"] is False
    assert tiers["Team"]["capacity"] is None
    assert tiers["Team"]["remaining"] == 3
    assert tiers["Team"]["limited_by_shared_capacity"] is True


async def test_pass_page_keeps_inactive_tiers_and_the_passes_sold_on_them(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    early_bird = await add_tier(lan, tier_name="Early bird", capacity=10)
    await add_tier(lan, tier_name="Regular")
    await buy_pass(client, fake_stripe, early_bird)
    await deactivate_tier(early_bird)

    tiers = await pass_tiers(client, staff, lan.event_id)

    assert tiers["Early bird"]["is_active"] is False
    assert tiers["Early bird"]["paid"] == 1
    assert tiers["Regular"]["is_active"] is True


async def test_a_charged_back_pass_order_no_longer_counts_as_paid(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    lan_pass = await add_tier(lan, capacity=5)
    charged_back = await buy_pass(client, fake_stripe, lan_pass)
    await buy_pass(client, fake_stripe, lan_pass)
    await send_chargeback(client, charged_back.payment_intent)

    [tier] = (await pass_tiers(client, staff, lan.event_id)).values()

    assert tier["paid"] == 1
    assert tier["remaining"] == 4


async def test_pass_page_gives_each_tiers_question_and_player_field_labels_by_key(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    await add_tier(
        lan,
        tier_name="Team",
        custom_fields=[
            {"key": "region", "label": "Your region", "type": "text"},
            {"key": "unlabelled", "type": "text"},
        ],
        player_fields=[
            {"key": "gamertag", "label": "Gamertag"},
            {"key": "twitter", "label": "Twitter / X"},
            {"key": "discord"},
        ],
    )

    tiers = await pass_tiers(client, staff, lan.event_id)

    assert tiers["Team"]["custom_field_labels"] == {"region": "Your region"}
    assert tiers["Team"]["player_field_labels"] == {
        "gamertag": "Gamertag",
        "twitter": "Twitter / X",
    }
