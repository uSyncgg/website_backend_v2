import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any, Literal

import httpx
import pytest
from sqlalchemy import select

from app.models.pass_orders import EventPassTiers, PassOrders
from app.services.pass_holds import expire_stale_holds
from main import app
from tests.support.fake_resend import FakeResend
from tests.support.fake_stripe import FakeStripe, send_chargeback, send_webhook
from tests.support.locks import requests_waiting, rows_held
from tests.support.passes import (
    Order,
    SlotsTaken,
    add_tier,
    age_order,
    buy_pass,
    create_lan,
    create_pass,
    delete_lan,
    make_lan_pending,
    mark_email_unsent,
    order_paid_at,
    order_pass,
    order_status,
    order_up_to_payment,
    order_with_status,
    place_order,
    refund,
    refund_in_full,
    slots_taken,
    start_payment,
    stripe_confirms_payment,
    stripe_rejects_payment,
)


async def receipt_event_path(client: httpx.AsyncClient, order_id: str) -> str | None:
    receipt = await client.get(f"/pass-orders/{order_id}/receipt")
    return receipt.json()["event_path"]


def sent_to(fake_resend: FakeResend, address: str) -> list[dict[str, Any]]:
    return [email for email in fake_resend.emails if email["to"] == [address]]


async def test_ordering_a_pass_holds_a_slot(client: httpx.AsyncClient):
    lan_pass = await create_pass(capacity=10, shared_capacity=20)

    order_id = await place_order(client, lan_pass)

    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)
    assert await order_status(client, order_id) == "pending"


@pytest.mark.parametrize(
    ("price_cents", "fee_cents", "total_cents"),
    [(2500, 125, 2625), (1010, 51, 1061), (1009, 50, 1059)],
)
async def test_buyer_pays_the_price_plus_the_platform_fee(
    client: httpx.AsyncClient,
    fake_stripe: FakeStripe,
    price_cents: int,
    fee_cents: int,
    total_cents: int,
):
    lan_pass = await create_pass(price_cents=price_cents)

    ordered = await order_pass(client, lan_pass)
    order_id = ordered.json()["pass_order_id"]
    started = await start_payment(client, order_id)

    assert ordered.json()["total_snapshot_cents"] == total_cents
    assert started.json()["total_snapshot_cents"] == total_cents
    [payment_intent] = fake_stripe.payment_intents.values()
    assert started.json()["client_secret"] == payment_intent["client_secret"]
    assert (payment_intent["amount"], payment_intent["currency"]) == (total_cents, "usd")
    receipt = (await client.get(f"/pass-orders/{order_id}/receipt")).json()
    assert receipt["price_snapshot_cents"] == price_cents
    assert receipt["fee_snapshot_cents"] == fee_cents
    assert receipt["total_snapshot_cents"] == total_cents


async def test_stripe_confirming_payment_marks_the_order_paid_and_emails_the_receipt(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    lan_pass = await create_pass(price_cents=2500, shared_capacity=20)
    order = await order_up_to_payment(client, fake_stripe, lan_pass, email="buyer@example.com")
    assert await order_status(client, order.id) == "pending"
    assert fake_resend.emails == []

    for _ in range(2):  # Stripe can send the same webhook again
        await stripe_confirms_payment(client, order)

        # Emails first: reading the order's status would send any that are missing.
        [receipt] = sent_to(fake_resend, "buyer@example.com")
        assert "$26.25" in receipt["html"]
        assert order.id in receipt["html"]
        assert len(sent_to(fake_resend, "host@example.com")) == 1
        assert await order_status(client, order.id) == "paid"
        assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)


async def test_html_the_buyer_types_is_escaped_for_the_host_and_left_out_of_the_receipt(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    def link(text: str) -> str:
        return f'<a href="https://evil.example">{text}</a>'

    lan_pass = await create_pass()

    await buy_pass(
        client,
        fake_stripe,
        lan_pass,
        email="buyer@example.com",
        name=link("name"),
        players=[
            {"gamertag": link("gamertag"), "socials": {link("social name"): link("social value")}}
        ],
        answers={link("answer key"): link("answer value")},
    )

    [host_email] = sent_to(fake_resend, "host@example.com")
    assert "<a" not in host_email["html"]
    for typed in [
        "name",
        "gamertag",
        "social name",
        "social value",
        "answer key",
        "answer value",
    ]:
        escaped = f"&lt;a href=&quot;https://evil.example&quot;&gt;{typed}&lt;/a&gt;"
        assert escaped in host_email["html"]
    [receipt] = sent_to(fake_resend, "buyer@example.com")
    assert "Hi there," in receipt["html"]
    assert "evil.example" not in receipt["html"]


@pytest.mark.parametrize(
    "name",
    [
        pytest.param(None, id="null"),
        pytest.param("", id="empty"),
        pytest.param("   ", id="spaces"),
    ],
)
async def test_pass_bought_without_a_name_emails_the_buyer_and_gives_the_host_their_email(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend, name: str | None
):
    lan_pass = await create_pass()

    await buy_pass(client, fake_stripe, lan_pass, email="buyer@example.com", name=name)

    [host_email] = sent_to(fake_resend, "host@example.com")
    assert "<p>buyer@example.com placed a pass order for the Spectator" in host_email["html"]
    assert len(sent_to(fake_resend, "buyer@example.com")) == 1


async def test_pass_bought_with_a_name_gives_the_host_that_name(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    lan_pass = await create_pass()

    await buy_pass(client, fake_stripe, lan_pass, name="Alex")

    [host_email] = sent_to(fake_resend, "host@example.com")
    assert host_email["subject"] == "New pass order for Test LAN"
    assert "<p>Alex placed a pass order for the Spectator" in host_email["html"]


async def test_host_email_gives_the_buyers_contact_email_escaped(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    lan_pass = await create_pass()

    await buy_pass(client, fake_stripe, lan_pass, email="<b>buyer</b>@example.com", name="Alex")

    [host_email] = sent_to(fake_resend, "host@example.com")
    assert "&lt;b&gt;buyer&lt;/b&gt;@example.com" in host_email["html"]
    assert "<b>" not in host_email["html"]
    assert "Team" not in host_email["html"]


async def test_host_email_for_a_team_pass_gives_the_team_name_escaped(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    lan_pass = await add_tier(await create_lan(), tier_name="Team", requires_team=True)

    await buy_pass(
        client, fake_stripe, lan_pass, email="captain@example.com", team_name="<i>Rx</i>"
    )

    [host_email] = sent_to(fake_resend, "host@example.com")
    assert "&lt;i&gt;Rx&lt;/i&gt;" in host_email["html"]
    assert "<i>" not in host_email["html"]
    assert "captain@example.com" in host_email["html"]


async def test_pass_bought_through_the_old_event_registration_paths_is_paid_and_receipted(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    lan_pass = await create_pass(price_cents=2500)
    [listed] = (await client.get(f"/event-registration/event/{lan_pass.lan_slug}/passes")).json()
    ordered = await client.post(
        "/event-registration/event-form-submission",
        json={
            "pass_tier_id": listed["id"],
            "team_name": None,
            "contact_username": "Alex",
            "contact_email": "buyer@example.com",
            "player_info": [],
            "custom_fields": {},
            "org_twitter": None,
        },
    )
    order_id = ordered.json()["registration_id"]
    started = await client.post(f"/event-registration/{order_id}/payment-intent")
    [payment_intent] = fake_stripe.payment_intents.values()

    await stripe_confirms_payment(client, Order(order_id, payment_intent))

    assert started.json()["total_snapshot_cents"] == 2625
    receipt = (await client.get(f"/event-registration/{order_id}/receipt")).json()
    assert receipt["payment_status"] == "paid"
    assert len(sent_to(fake_resend, "buyer@example.com")) == 1


async def test_new_payment_intents_name_their_pass_order(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    order = await order_up_to_payment(client, fake_stripe, await create_pass())

    assert order.payment_intent["metadata"]["pass_order_id"] == order.id
    assert "registration_id" not in order.payment_intent["metadata"]


async def test_pass_bought_after_its_lan_was_deleted_is_paid_and_emailed_without_a_lan_name(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    lan_pass = await create_pass()
    order = await order_up_to_payment(client, fake_stripe, lan_pass, email="buyer@example.com")
    await delete_lan(lan_pass)

    await stripe_confirms_payment(client, order)

    # Emails first: reading the order's status would send any that are missing.
    [receipt] = sent_to(fake_resend, "buyer@example.com")
    assert receipt["subject"] == "Your pass is confirmed"
    assert "your pass is confirmed.</p>" in receipt["html"]
    [host_email] = sent_to(fake_resend, "host@example.com")
    assert host_email["subject"] == "New pass order for Spectator"
    assert "<h2>New pass order for Spectator</h2>" in host_email["html"]
    assert await order_status(client, order.id) == "paid"


async def test_receipt_gives_the_path_of_its_lan(client: httpx.AsyncClient):
    lan_pass = await create_pass()
    order_id = await place_order(client, lan_pass)

    assert await receipt_event_path(client, order_id) == f"/{lan_pass.lan_slug}"


async def test_receipt_gives_no_path_once_its_lan_is_deleted(client: httpx.AsyncClient):
    lan_pass = await create_pass()
    order_id = await place_order(client, lan_pass)
    await delete_lan(lan_pass)

    assert await receipt_event_path(client, order_id) is None


async def test_receipt_gives_no_path_while_its_lan_is_pending(client: httpx.AsyncClient):
    lan_pass = await create_pass()
    order_id = await place_order(client, lan_pass)
    await make_lan_pending(lan_pass)

    assert await receipt_event_path(client, order_id) is None


async def test_receipt_email_that_fails_to_send_does_not_undo_the_order(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    lan_pass = await create_pass(shared_capacity=20)
    fake_resend.down = True

    order = await buy_pass(client, fake_stripe, lan_pass)

    assert "Your pass is confirmed" in [email["subject"] for email in fake_resend.refused_emails]
    assert await order_status(client, order.id) == "paid"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)


@pytest.mark.parametrize(("capacity", "shared_capacity"), [(1, 20), (10, 1)])
async def test_sold_out_pass_refuses_the_order_and_takes_no_slot(
    client: httpx.AsyncClient, capacity: int, shared_capacity: int
):
    lan_pass = await create_pass(capacity=capacity, shared_capacity=shared_capacity)
    await place_order(client, lan_pass)

    refused = await order_pass(client, lan_pass)

    assert refused.status_code == 409
    assert refused.json()["detail"] == "This pass is sold out"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)


async def test_two_buyers_ordering_the_last_pass_at_once_result_in_one_order(
    client: httpx.AsyncClient,
):
    lan_pass = await create_pass(capacity=1)

    async with rows_held(select(EventPassTiers).where(EventPassTiers.id == lan_pass.tier_id)):
        orders = [asyncio.create_task(order_pass(client, lan_pass)) for _ in range(2)]
        await requests_waiting(2)
    responses = await asyncio.gather(*orders)

    assert sorted(response.status_code for response in responses) == [200, 409]
    [refused] = [response for response in responses if response.status_code == 409]
    assert refused.json()["detail"] == "This pass is sold out"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=None)


@pytest.mark.parametrize("started_paying", [True, False])
async def test_sweeper_releases_an_unpaid_hold_after_30_minutes(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, started_paying: bool
):
    lan_pass = await create_pass(capacity=1, shared_capacity=1)
    if started_paying:
        order_id = (await order_up_to_payment(client, fake_stripe, lan_pass)).id
    else:
        order_id = await place_order(client, lan_pass)

    await age_order(order_id, minutes=29)
    await expire_stale_holds(app.state.stripe)

    assert await order_status(client, order_id) == "pending"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)

    await age_order(order_id, minutes=31)
    await expire_stale_holds(app.state.stripe)

    assert await order_status(client, order_id) == "expired"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=0, shared=0)
    # So the buyer can't still pay on it.
    assert all(intent["status"] == "canceled" for intent in fake_stripe.payment_intents.values())
    assert (await order_pass(client, lan_pass)).status_code == 200


async def test_sweeper_keeps_the_slot_while_stripe_is_processing_the_payment(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    lan_pass = await create_pass(capacity=1, shared_capacity=1)
    order = await order_up_to_payment(client, fake_stripe, lan_pass)
    order.payment_intent["status"] = "processing"
    await age_order(order.id, minutes=31)

    await expire_stale_holds(app.state.stripe)

    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)

    await stripe_confirms_payment(client, order)

    assert await order_status(client, order.id) == "paid"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)


@pytest.mark.parametrize("swept", [True, False])
async def test_paying_on_an_expired_hold_is_refused(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, swept: bool
):
    lan_pass = await create_pass()
    order_id = await place_order(client, lan_pass)
    await age_order(order_id, minutes=31)
    if swept:
        await expire_stale_holds(app.state.stripe)

    refused = await start_payment(client, order_id)

    assert refused.status_code == 410
    assert fake_stripe.payment_intents == {}


@pytest.mark.parametrize("swept", [True, False])
async def test_reopening_payment_on_an_expired_hold_is_refused(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, swept: bool
):
    order = await order_up_to_payment(client, fake_stripe, await create_pass())
    await age_order(order.id, minutes=31)
    if swept:
        await expire_stale_holds(app.state.stripe)

    refused = await start_payment(client, order.id)

    assert refused.status_code == 410
    assert len(fake_stripe.payment_intents) == 1


async def test_reopening_payment_on_a_refunded_order_is_refused(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    order = await buy_pass(client, fake_stripe, await create_pass(price_cents=2500))
    await refund(client, order, amount_refunded=2625, refunded=True)

    refused = await start_payment(client, order.id)

    assert refused.status_code == 410
    assert len(fake_stripe.payment_intents) == 1


@pytest.mark.parametrize("minutes_ago", [0, 31])
@pytest.mark.parametrize("stripe_status", ["succeeded", "processing"])
async def test_reopening_payment_before_the_webhook_arrives_does_not_charge_again(
    client: httpx.AsyncClient,
    fake_stripe: FakeStripe,
    fake_resend: FakeResend,
    stripe_status: str,
    minutes_ago: int,
):
    order = await order_up_to_payment(
        client, fake_stripe, await create_pass(), email="buyer@example.com"
    )
    order.payment_intent["status"] = stripe_status
    await age_order(order.id, minutes=minutes_ago)

    reopened = await start_payment(client, order.id)

    assert reopened.status_code == 409
    assert len(fake_stripe.payment_intents) == 1
    assert await order_status(client, order.id) == "pending"

    await stripe_confirms_payment(client, order)

    # Emails first: reading the order's status would send any that are missing.
    assert len(sent_to(fake_resend, "buyer@example.com")) == 1
    assert await order_status(client, order.id) == "paid"


async def test_opening_payment_in_two_tabs_at_once_gets_one_payment_intent(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    order_id = await place_order(client, await create_pass())

    # Both have their PaymentIntent by the time they wait to save it.
    async with rows_held(select(PassOrders).where(PassOrders.id == uuid.UUID(order_id))):
        tabs = [asyncio.create_task(start_payment(client, order_id)) for _ in range(2)]
        await requests_waiting(2)
    first, second = await asyncio.gather(*tabs)

    assert (first.status_code, second.status_code) == (200, 200)
    assert first.json()["client_secret"] == second.json()["client_secret"]
    assert len(fake_stripe.payment_intents) == 1


async def test_opening_payment_while_another_tab_is_still_creating_it_succeeds(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    order_id = await place_order(client, await create_pass())
    fake_stripe.creates_to_refuse = 1

    started = await start_payment(client, order_id)

    assert started.status_code == 200
    [payment_intent] = fake_stripe.payment_intents.values()
    assert started.json()["client_secret"] == payment_intent["client_secret"]


async def test_order_released_while_its_payment_intent_is_created_is_refused(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    lan_pass = await create_pass(shared_capacity=20)
    order_id = await place_order(client, lan_pass)

    async def hold_expires() -> None:
        await age_order(order_id, minutes=31)
        await expire_stale_holds(app.state.stripe)

    fake_stripe.during_next_create = hold_expires

    refused = await start_payment(client, order_id)

    assert len(fake_stripe.payment_intents) == 1
    assert refused.status_code == 410
    assert "client_secret" not in refused.json()
    assert await order_status(client, order_id) == "expired"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=0, shared=0)


async def test_order_paid_in_another_tab_while_its_payment_intent_is_created_is_refused(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    lan_pass = await create_pass(shared_capacity=20)
    order_id = await place_order(client, lan_pass)

    async def other_tab_pays() -> None:
        assert (await start_payment(client, order_id)).status_code == 200
        [payment_intent] = fake_stripe.payment_intents.values()
        await stripe_confirms_payment(client, Order(order_id, payment_intent))

    fake_stripe.during_next_create = other_tab_pays

    refused = await start_payment(client, order_id)

    assert len(fake_stripe.payment_intents) == 1
    assert refused.status_code == 409
    assert "client_secret" not in refused.json()
    assert await order_status(client, order_id) == "paid"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)


async def test_reopening_payment_on_a_canceled_payment_intent_is_refused(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    order = await order_up_to_payment(client, fake_stripe, await create_pass())
    order.payment_intent["status"] = "canceled"

    refused = await start_payment(client, order.id)

    assert refused.status_code == 410
    assert len(fake_stripe.payment_intents) == 1


async def test_full_refund_gives_the_slot_back_once(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    lan_pass = await create_pass(price_cents=2500, shared_capacity=20)
    # The slot of a second buyer, which a refund counted twice would give away.
    await buy_pass(client, fake_stripe, lan_pass)
    order = await buy_pass(client, fake_stripe, lan_pass)
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=2, shared=2)

    for _ in range(2):
        await refund(client, order, amount_refunded=2625, refunded=True)

        assert await order_status(client, order.id) == "refunded"
        assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)


async def test_partial_refund_keeps_the_slot(client: httpx.AsyncClient, fake_stripe: FakeStripe):
    lan_pass = await create_pass(price_cents=2500, shared_capacity=20)
    order = await buy_pass(client, fake_stripe, lan_pass)

    await refund(client, order, amount_refunded=2624, refunded=False)

    assert await order_status(client, order.id) == "paid"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)


async def test_chargeback_gives_the_slot_back_once(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    lan_pass = await create_pass(shared_capacity=20)
    await buy_pass(client, fake_stripe, lan_pass)
    order = await buy_pass(client, fake_stripe, lan_pass)
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=2, shared=2)

    for _ in range(2):
        await send_chargeback(client, order.payment_intent)

        assert await order_status(client, order.id) == "refunded"
        assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)


async def test_winning_a_pass_chargeback_alerts_usync_and_does_not_restore_the_slot(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    lan_pass = await create_pass(shared_capacity=20)
    order = await buy_pass(client, fake_stripe, lan_pass)
    await send_chargeback(client, order.payment_intent)
    assert sent_to(fake_resend, "money-alerts@example.com") == []

    await send_chargeback(client, order.payment_intent, won=True)

    [alert] = sent_to(fake_resend, "money-alerts@example.com")
    assert alert["subject"] == "uSync won a pass chargeback"
    assert order.id in alert["html"]
    assert await order_status(client, order.id) == "refunded"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=0, shared=0)


@pytest.mark.parametrize("status", ["pending", "payment_failed"])
async def test_failed_payment_on_an_unpaid_order_keeps_its_slot(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, status: str
):
    lan_pass = await create_pass(shared_capacity=20)
    order = await order_with_status(client, fake_stripe, lan_pass, status)

    await stripe_rejects_payment(client, order)

    assert await order_status(client, order.id) == "payment_failed"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)


@pytest.mark.parametrize("status", ["paid", "refunded", "expired", "canceled"])
async def test_late_failed_payment_changes_nothing(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, status: str
):
    lan_pass = await create_pass(shared_capacity=20)
    # The slot of a second buyer, which releasing the late order's slot again would give away.
    await buy_pass(client, fake_stripe, lan_pass)
    order = await order_with_status(client, fake_stripe, lan_pass, status)
    slots_before = await slots_taken(client, lan_pass)

    await stripe_rejects_payment(client, order)
    await age_order(order.id, minutes=31)
    await expire_stale_holds(app.state.stripe)

    assert await order_status(client, order.id) == status
    assert await slots_taken(client, lan_pass) == slots_before


@pytest.mark.parametrize("status", ["pending", "payment_failed"])
async def test_successful_payment_on_an_unpaid_order_marks_it_paid_and_sends_the_emails(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend, status: str
):
    lan_pass = await create_pass(shared_capacity=20)
    order = await order_with_status(
        client, fake_stripe, lan_pass, status, email="buyer@example.com"
    )

    await stripe_confirms_payment(client, order)

    # Emails first: reading the order's status would send any that are missing.
    assert len(sent_to(fake_resend, "buyer@example.com")) == 1
    assert len(sent_to(fake_resend, "host@example.com")) == 1
    assert await order_status(client, order.id) == "paid"
    assert await order_paid_at(order.id) is not None
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)


async def test_repeated_successful_payment_keeps_when_the_order_was_paid(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    order = await order_with_status(client, fake_stripe, await create_pass(), "paid")
    first_paid_at = await order_paid_at(order.id)
    assert first_paid_at is not None

    await stripe_confirms_payment(client, order)

    assert await order_paid_at(order.id) == first_paid_at
    assert await order_status(client, order.id) == "paid"


@pytest.mark.parametrize("unsent_to", ["buyer", "host"])
async def test_repeated_successful_payment_sends_only_the_email_not_yet_sent(
    client: httpx.AsyncClient,
    fake_stripe: FakeStripe,
    fake_resend: FakeResend,
    unsent_to: Literal["buyer", "host"],
):
    order = await order_with_status(
        client, fake_stripe, await create_pass(), "paid", email="buyer@example.com"
    )
    await mark_email_unsent(order.id, unsent_to)
    fake_resend.emails.clear()

    await stripe_confirms_payment(client, order)

    assert [email["to"] for email in fake_resend.emails] == [[f"{unsent_to}@example.com"]]


async def test_late_successful_payment_on_a_refunded_order_changes_nothing_and_emails_no_one(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    lan_pass = await create_pass(shared_capacity=20)
    order = await order_with_status(client, fake_stripe, lan_pass, "refunded")
    await mark_email_unsent(order.id, "buyer")
    await mark_email_unsent(order.id, "host")
    first_paid_at = await order_paid_at(order.id)
    fake_resend.emails.clear()

    await stripe_confirms_payment(client, order)

    assert await order_status(client, order.id) == "refunded"
    assert await order_paid_at(order.id) == first_paid_at
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=0, shared=0)
    assert fake_resend.emails == []


@pytest.mark.parametrize("status", ["expired", "canceled"])
async def test_late_successful_payment_on_a_released_order_asks_staff_to_refund_it(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend, status: str
):
    lan_pass = await create_pass(price_cents=2500, shared_capacity=20)
    order = await order_with_status(
        client, fake_stripe, lan_pass, status, email="buyer@example.com"
    )
    # A paid order would clash with this one: a buyer can have one live order per pass.
    reordered_id = await place_order(client, lan_pass, email="buyer@example.com")

    await stripe_confirms_payment(client, order)

    assert await order_status(client, order.id) == status
    assert await order_paid_at(order.id) is None
    assert await order_status(client, reordered_id) == "pending"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)
    [alert] = fake_resend.emails
    assert alert["to"] == ["money-alerts@example.com"]
    assert alert["subject"] == "Refund a pass payment in Stripe"
    for detail in [order.id, order.payment_intent["id"], "buyer@example.com", "$26.25", status]:
        assert detail in alert["html"]


async def test_stripe_resends_a_late_successful_payment_until_staff_are_emailed(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    order = await order_with_status(client, fake_stripe, await create_pass(), "expired")
    fake_resend.down = True

    webhook = await send_webhook(client, "payment_intent.succeeded", order.payment_intent)

    # Stripe resends a webhook that gets an error.
    assert webhook.status_code == 500
    assert await order_status(client, order.id) == "expired"

    fake_resend.down = False
    await stripe_confirms_payment(client, order)

    [alert] = fake_resend.emails
    assert alert["to"] == ["money-alerts@example.com"]


async def take_money_back(client: httpx.AsyncClient, order: Order, how: str) -> None:
    if how == "refund":
        await refund_in_full(client, order)
    else:
        await send_chargeback(client, order.payment_intent)


@pytest.mark.parametrize("how", ["refund", "chargeback"])
@pytest.mark.parametrize("status", ["pending", "payment_failed", "paid"])
async def test_money_taken_back_before_or_after_the_success_webhook_frees_the_slot_once(
    client: httpx.AsyncClient,
    fake_stripe: FakeStripe,
    fake_resend: FakeResend,
    status: str,
    how: str,
):
    lan_pass = await create_pass(shared_capacity=20)
    # The slot of a second buyer, which freeing a slot twice would give away.
    await buy_pass(client, fake_stripe, lan_pass)
    order = await order_with_status(client, fake_stripe, lan_pass, status)
    fake_resend.emails.clear()

    await take_money_back(client, order, how)

    assert await order_status(client, order.id) == "refunded"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)

    await stripe_confirms_payment(client, order)
    await take_money_back(client, order, how)

    assert await order_status(client, order.id) == "refunded"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)
    assert fake_resend.emails == []


@pytest.mark.parametrize("how", ["refund", "chargeback"])
@pytest.mark.parametrize("status", ["expired", "canceled", "refunded"])
async def test_money_taken_back_on_a_released_order_changes_nothing(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, status: str, how: str
):
    lan_pass = await create_pass(shared_capacity=20)
    await buy_pass(client, fake_stripe, lan_pass)
    order = await order_with_status(client, fake_stripe, lan_pass, status)

    await take_money_back(client, order, how)

    assert await order_status(client, order.id) == status
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=1)


@pytest.mark.parametrize(
    ("stripe_says", "emailed"),
    [
        (stripe_confirms_payment, [["money-alerts@example.com"]]),
        (stripe_rejects_payment, []),
    ],
)
async def test_webhook_arriving_while_the_sweeper_expires_the_order_does_not_undo_it(
    client: httpx.AsyncClient,
    fake_stripe: FakeStripe,
    fake_resend: FakeResend,
    stripe_says: Callable[[httpx.AsyncClient, Order], Awaitable[None]],
    emailed: list[list[str]],
):
    lan_pass = await create_pass(shared_capacity=20)
    order = await order_up_to_payment(client, fake_stripe, lan_pass)
    await age_order(order.id, minutes=31)

    # The webhook reads the order as pending, but the sweeper is ahead of it to change it.
    async with rows_held(select(PassOrders).where(PassOrders.id == uuid.UUID(order.id))):
        sweep = asyncio.create_task(expire_stale_holds(app.state.stripe))
        await requests_waiting(1)
        webhook = asyncio.create_task(stripe_says(client, order))
        await requests_waiting(2)
    await asyncio.gather(sweep, webhook)

    assert [email["to"] for email in fake_resend.emails] == emailed
    assert await order_status(client, order.id) == "expired"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=0, shared=0)


# Both APIs serve the same handlers, so buyers on either read pass wording, never "registration".
BOTH_APIS = ["/pass-orders", "/event-registration"]


@pytest.mark.parametrize("api", BOTH_APIS)
async def test_unknown_pass_order_is_not_found(client: httpx.AsyncClient, api: str):
    unknown = uuid.uuid4()

    for missing in [
        await client.post(f"{api}/{unknown}/payment-intent"),
        await client.get(f"{api}/{unknown}/receipt"),
    ]:
        assert missing.status_code == 404
        assert missing.json()["detail"] == "Pass order not found"


@pytest.mark.parametrize("api", BOTH_APIS)
async def test_paying_an_expired_pass_hold_asks_the_buyer_to_order_again(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, api: str
):
    order_id = await place_order(client, await create_pass())
    await age_order(order_id, minutes=31)

    refused = await client.post(f"{api}/{order_id}/payment-intent")

    assert refused.status_code == 410
    assert refused.json()["detail"] == "Your pass hold expired. Please order the pass again."


@pytest.mark.parametrize("api", BOTH_APIS)
async def test_paying_a_paid_pass_order_again_is_refused(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, api: str
):
    order = await buy_pass(client, fake_stripe, await create_pass())

    refused = await client.post(f"{api}/{order.id}/payment-intent")

    assert refused.status_code == 409
    assert refused.json()["detail"] == "Pass order already paid"


@pytest.mark.parametrize("api", BOTH_APIS)
async def test_ordering_the_same_pass_twice_says_the_buyer_already_has_a_pass_order(
    client: httpx.AsyncClient, api: str
):
    lan_pass = await create_pass()
    await place_order(client, lan_pass, email="buyer@example.com")

    refused = await client.post(
        f"{api}/event-form-submission",
        json={
            "pass_tier_id": str(lan_pass.tier_id),
            "team_name": None,
            "contact_username": "Buyer",
            "contact_email": "buyer@example.com",
            "player_info": [{"gamertag": "Buyer", "socials": {}}],
            "custom_fields": {},
            "org_twitter": None,
        },
    )

    assert refused.status_code == 409
    assert refused.json()["detail"] == "You already have a pass order for this pass"
