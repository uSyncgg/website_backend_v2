from typing import Unpack

import httpx
import pytest
from sqlalchemy import select

from app.core.db import AsyncSessionLocal
from app.models.admin import AdminAuditLog
from tests.support.accounts import (
    add_player_profile,
    create_account,
    create_staff,
    delete_own_account,
)
from tests.support.event_records import is_stored, stored_event
from tests.support.fake_stripe import FakeStripe
from tests.support.hosted_events import (
    HostedEvent,
    add_entry,
    cancel_as_host,
    cancel_as_staff,
    create_event,
    create_team,
    event_page,
)
from tests.support.listed_brackets import create_bracket
from tests.support.outside_services import OutsideServices
from tests.support.passes import (
    Lan,
    Order,
    OrderDetails,
    Pass,
    add_tier,
    create_lan,
    order_up_to_payment,
    order_with_status,
    refund_in_full,
    stripe_confirms_payment,
)
from tests.support.responses import json_object

# An event held money if it has a ledger account or a pass order that was ever paid, even if
# refunded since. Then only money staff can cancel it, and nobody can delete it.

EVER_PAID = [
    "paid",
    "refunded",
    "refunded before the payment's webhook",
    "paid once expired",
    "paid once canceled",
]
NEVER_PAID = ["pending", "payment_failed", "expired", "canceled"]


async def add_pass(event: HostedEvent) -> Pass:
    stored = await stored_event(event.public_id)
    return await add_tier(Lan(event_id=stored.id, slug=event.public_id))


async def place(
    client: httpx.AsyncClient,
    fake_stripe: FakeStripe,
    lan_pass: Pass,
    order: str,
    **details: Unpack[OrderDetails],
) -> Order:
    """A pass order that went the way `order` says."""

    match order:
        case "pending":
            return await order_up_to_payment(client, fake_stripe, lan_pass, **details)
        case "refunded before the payment's webhook":
            placed = await order_up_to_payment(client, fake_stripe, lan_pass, **details)
            await refund_in_full(client, placed)
            return placed
        case "paid once expired" | "paid once canceled":
            released = order.removeprefix("paid once ")
            placed = await order_with_status(client, fake_stripe, lan_pass, released, **details)
            await stripe_confirms_payment(client, placed)
            return placed
        case _:
            return await order_with_status(client, fake_stripe, lan_pass, order, **details)


async def staff_cancels_logged() -> list[tuple[str, object]]:
    async with AsyncSessionLocal() as db:
        rows = await db.scalars(select(AdminAuditLog).where(AdminAuditLog.action == "event_cancel"))
        return [(row.admin_email, row.details) for row in rows]


async def test_any_staff_can_cancel_an_event_that_never_held_money(client: httpx.AsyncClient):
    event = await create_event(team_size=2)
    await add_entry(event, await create_team(2))
    staff = await create_staff(can_manage_money=False)

    cancelled = await cancel_as_staff(client, event, staff)

    assert cancelled.status_code == 200, cancelled.text
    page = await event_page(client, event)
    assert (page["stage"], page["money"]["cancelReason"]) == ("cancelled", "admin")
    details = {
        "event_id": event.public_id,
        "event_name": page["name"],
        "reason": "The host disappeared",
    }
    assert await staff_cancels_logged() == [(staff.email, details)]


@pytest.mark.parametrize("order", EVER_PAID)
async def test_only_money_staff_can_cancel_an_event_whose_pass_was_ever_paid_for(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, order: str
):
    event = await create_event()
    await place(client, fake_stripe, await add_pass(event), order)

    refused = await cancel_as_staff(client, event, await create_staff(can_manage_money=False))

    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"] == "Only admins allowed to manage money can do this."
    assert (await event_page(client, event))["stage"] == "registration"
    assert await staff_cancels_logged() == []

    cancelled = await cancel_as_staff(client, event, await create_staff())

    assert cancelled.status_code == 200, cancelled.text
    assert (await event_page(client, event))["stage"] == "cancelled"


@pytest.mark.parametrize("order", NEVER_PAID)
async def test_a_pass_order_that_was_never_paid_isnt_money_held(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, order: str
):
    event = await create_event()
    await place(client, fake_stripe, await add_pass(event), order)

    cancelled = await cancel_as_staff(client, event, await create_staff(can_manage_money=False))

    assert cancelled.status_code == 200, cancelled.text


@pytest.mark.parametrize("order", EVER_PAID)
async def test_an_event_whose_pass_was_paid_for_cant_be_deleted(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, order: str
):
    event, staff = await create_event(), await create_staff()
    await place(client, fake_stripe, await add_pass(event), order)
    cancelled = await cancel_as_host(client, event)
    assert cancelled.status_code == 200, cancelled.text

    for account in (event.host, staff):
        refused = await client.delete(f"/brackets/{event.public_id}", headers=account.headers)

        assert refused.status_code == 409, refused.text
        assert refused.json()["detail"].startswith("Money has been paid into this event")
    assert (await event_page(client, event))["stage"] == "cancelled"


@pytest.mark.parametrize("order", ["paid", "expired"])
@pytest.mark.parametrize("deleting", ["profile", "account"])
async def test_deleting_a_host_keeps_the_bracket_of_a_lan_whose_pass_was_paid_for(
    client: httpx.AsyncClient,
    fake_stripe: FakeStripe,
    outside_services: OutsideServices,
    deleting: str,
    order: str,
):
    host = await create_account("host")
    await add_player_profile(host)
    lan = await create_lan(host=host)
    lan_pass = await add_tier(lan, requires_team=True, team_size=4)
    created = await create_bracket(client, await create_staff(), lan)
    public_id = json_object(created, 201)["public_id"]
    await place(client, fake_stripe, lan_pass, order, team_name="Alpha")
    cancelled = await client.post(f"/brackets/{public_id}/cancel", headers=host.headers)
    assert cancelled.status_code == 200, cancelled.text

    if deleting == "profile":
        deleted = await client.delete("/users/me/profiles/host", headers=host.headers)
        assert deleted.status_code == 200, deleted.text
    else:
        await delete_own_account(client, outside_services, host)

    assert await is_stored(lan.event_id, public_id) == (True, order == "paid")


async def test_money_staff_can_delete_the_bracket_of_a_lan_whose_pass_was_paid_for(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    staff, lan = await create_staff(), await create_lan()
    lan_pass = await add_tier(lan, requires_team=True, team_size=4)
    public_id = json_object(await create_bracket(client, staff, lan), 201)["public_id"]
    await place(client, fake_stripe, lan_pass, "paid", team_name="Alpha")

    deleted = await client.delete(f"/brackets/{public_id}", headers=staff.headers)

    assert deleted.status_code == 204, deleted.text
    # The passes are the listing's, which stays.
    assert await is_stored(lan.event_id, public_id) == (True, False)
