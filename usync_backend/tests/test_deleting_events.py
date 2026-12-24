import asyncio
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.admin import AdminAuditLog
from app.models.host_data import Events
from app.services.pass_holds import expire_stale_holds
from main import app
from tests.support.accounts import Account, create_account, create_staff
from tests.support.event_drafts import LISTED_TOURNAMENT, publish_draft, start_draft
from tests.support.event_records import is_stored, stored_event
from tests.support.fake_stripe import FakeStripe
from tests.support.hosted_events import (
    HostedEvent,
    add_entries,
    add_event_admin,
    cancel_as_host,
    cancel_as_staff,
    create_event,
    entry_ids,
    event_page,
    live_event,
    publish_bracket,
    save_draft_bracket,
)
from tests.support.listed_brackets import add_listed_entrant, create_bracket
from tests.support.listings import create_league
from tests.support.locks import requests_waiting, rows_held
from tests.support.notifications import about_event, notifications
from tests.support.passes import (
    Lan,
    add_shared_capacity,
    add_tier,
    age_order,
    order_pass,
    order_status,
    order_up_to_payment,
    order_with_status,
    place_order,
)
from tests.support.responses import json_object
from tests.support.whole_events import (
    DAY,
    cached_listings_with,
    cancel,
    delete,
    lan_stage,
    lan_starting,
    staff_cancel,
)

# Deleting an event, listed or hosted, that never held money (test_held_money has those that did).
# Who may, and in which stage, is in the event permission and stage tables.

CANT_DELETE_STARTED = "This event has started, so only uSync can delete it. Contact uSync support."
WENT_LIVE = "This event went live, so only uSync can delete it. Contact uSync support."
STAFF_BUILT = (
    "uSync staff built this event's bracket, so only uSync can delete it. Contact uSync support."
)
UNRELEASED = (
    "Someone may still be paying for a pass to this event, so it can't be deleted yet. "
    "Try again in a while."
)


async def lan_status(client: httpx.AsyncClient, lan: Lan) -> int:
    return (await client.get(f"/events/lans/{lan.slug}/information")).status_code


def refusal(response: httpx.Response) -> tuple[int, str]:
    return response.status_code, response.json()["detail"]


# ---- what goes ---------------------------------------------------------------------------


async def test_deleting_a_lan_removes_its_bracket_passes_and_unpaid_orders(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    owner, staff = await create_account("host"), await create_staff()
    lan = await lan_starting(DAY, owner=owner, days=3)
    shared = await add_shared_capacity(lan, 10)
    team_pass = await add_tier(
        lan, tier_name="Team", requires_team=True, team_size=4, shared_capacity_id=shared
    )
    unsold = await add_tier(lan, tier_name="VIP", shared_capacity_id=shared)
    starts_at = (clock.now() + DAY).isoformat()
    public_id = json_object(await create_bracket(client, staff, lan, starts_at=starts_at), 201)[
        "public_id"
    ]
    await add_listed_entrant(client, staff, lan, "Alpha")
    unpaid = await order_up_to_payment(client, fake_stripe, team_pass, team_name="Bravo")
    json_object(await cancel(client, lan.event_id, owner))

    deleted = await delete(client, lan.event_id, staff)

    assert deleted.status_code == 204, deleted.text
    gone = [
        await client.get(f"/events/lans/{lan.slug}/information"),
        await client.get(f"/brackets/{public_id}"),
        await client.get(f"/pass-orders/event/{lan.slug}/passes"),
        await client.get(f"/admin/passes/events/{lan.event_id}", headers=staff.headers),
        await client.get(f"/pass-orders/{unpaid.id}/receipt"),
        await order_pass(client, unsold),
        await delete(client, lan.event_id, owner),
    ]
    assert [response.status_code for response in gone] == [404] * len(gone)


async def test_staff_delete_a_listed_league_and_tournament(client: httpx.AsyncClient):
    host, staff = await create_account("host"), await create_staff(can_manage_money=False)
    league = await create_league(
        name="Autumn League",
        path="/autumn-league",
        game="Halo",
        url="https://example.com",
        team_size="4v4",
        seasonality="Fall",
        region="NA",
    )
    draft = LISTED_TOURNAMENT | {"hostProfile": host.profile_public_id}
    tournament = json_object(
        await publish_draft(client, host, await start_draft(client, host, **draft))
    )
    pages = [
        "/events/leagues/Halo/autumn-league/information",
        f"/events/tournaments{tournament['path']}/information",
    ]
    assert [(await client.get(page)).status_code for page in pages] == [200, 200]

    for event_id in (league, tournament["id"]):
        deleted = await delete(client, event_id, staff)
        assert deleted.status_code == 204, deleted.text

    assert [(await client.get(page)).status_code for page in pages] == [404, 404]


async def test_a_deleted_event_leaves_the_cached_listings_right_away(client: httpx.AsyncClient):
    lan = await lan_starting(DAY, path="/frag-fest", verified=True)
    assert await cached_listings_with(client, lan) == {"game", "type", "sitemap"}

    assert (await delete(client, lan.event_id, await create_staff())).status_code == 204

    assert await cached_listings_with(client, lan) == set()


async def test_only_events_can_be_deleted(client: httpx.AsyncClient):
    staff = await create_staff()

    for event_id in (uuid.uuid4(), "evt-unknown"):
        assert refusal(await delete(client, event_id, staff)) == (404, "Event not found.")


# ---- cancelled before it began -----------------------------------------------------------


@pytest.mark.parametrize("cancelled_by", ["owner", "staff"])
async def test_an_owner_deletes_a_lan_cancelled_before_it_started(
    client: httpx.AsyncClient, cancelled_by: str
):
    owner = await create_account("host")
    lan = await lan_starting(DAY, owner=owner)
    if cancelled_by == "owner":
        json_object(await cancel(client, lan.event_id, owner))
    else:
        json_object(await staff_cancel(client, lan.event_id, await create_staff()))

    assert (await delete(client, lan.event_id, owner)).status_code == 204

    assert await lan_status(client, lan) == 404


async def test_a_lan_cancelled_before_its_start_can_still_be_deleted_after_it(
    client: httpx.AsyncClient,
):
    owner = await create_account("host")
    lan = await lan_starting(-DAY, owner=owner, cancelled_at=clock.now() - 2 * DAY)

    assert (await delete(client, lan.event_id, owner)).status_code == 204


async def test_an_owner_cant_delete_a_lan_staff_cancelled_after_it_started(
    client: httpx.AsyncClient,
):
    owner, staff = await create_account("host"), await create_staff(can_manage_money=False)
    lan = await lan_starting(-DAY, days=3, owner=owner)
    json_object(await staff_cancel(client, lan.event_id, staff))

    assert refusal(await delete(client, lan.event_id, owner)) == (409, CANT_DELETE_STARTED)
    assert await lan_stage(client, lan) == "cancelled"

    assert (await delete(client, lan.event_id, staff)).status_code == 204


async def test_an_owner_cant_delete_a_lan_with_a_staff_built_bracket(client: httpx.AsyncClient):
    owner, staff = await create_account("host"), await create_staff(can_manage_money=False)
    lan = await lan_starting(DAY, owner=owner, days=3)
    await add_tier(lan, requires_team=True, team_size=4)
    starts_at = (clock.now() + DAY).isoformat()
    created = await create_bracket(client, staff, lan, starts_at=starts_at)
    public_id = json_object(created, 201)["public_id"]
    json_object(await cancel(client, lan.event_id, owner))

    assert refusal(await delete(client, lan.event_id, owner)) == (409, STAFF_BUILT)
    assert await is_stored(lan.event_id, public_id) == (True, True)

    assert (await delete(client, lan.event_id, staff)).status_code == 204
    assert await is_stored(lan.event_id, public_id) == (False, False)


async def test_a_listed_lans_bracket_id_doesnt_delete_the_lan(client: httpx.AsyncClient):
    owner, staff = await create_account("host"), await create_staff()
    lan = await lan_starting(DAY, owner=owner, days=3)
    await add_tier(lan, requires_team=True, team_size=4)
    starts_at = (clock.now() + DAY).isoformat()
    created = await create_bracket(client, staff, lan, starts_at=starts_at)
    public_id = json_object(created, 201)["public_id"]

    for account in (owner, staff):
        assert refusal(await delete(client, public_id, account)) == (404, "Event not found.")

    assert await is_stored(lan.event_id, public_id) == (True, True)


async def draft_event(client: httpx.AsyncClient) -> HostedEvent:
    """A free hosted event of 4 teams with a draft bracket."""

    event = await create_event(team_size=2)
    seeds = entry_ids(await add_entries(event, 4))
    json_object(await save_draft_bracket(client, event, seeds, event.host))
    return event


async def staff_reset(client: httpx.AsyncClient, event: HostedEvent) -> None:
    staff = await create_staff(can_manage_money=False)
    reset = await client.delete(f"/admin/events/{event.public_id}/bracket", headers=staff.headers)
    assert reset.status_code == 204, reset.text


async def test_an_owner_cant_delete_an_event_that_was_live_before_staff_reset_its_bracket(
    client: httpx.AsyncClient,
):
    event = await draft_event(client)
    json_object(await publish_bracket(client, event, event.host))
    await staff_reset(client, event)
    json_object(await cancel_as_host(client, event))

    assert refusal(await delete(client, event.public_id, event.host)) == (409, WENT_LIVE)
    assert (await event_page(client, event, event.host))["canDelete"] is False


async def test_an_owner_can_delete_an_event_whose_draft_bracket_staff_reset(
    client: httpx.AsyncClient,
):
    event = await draft_event(client)
    await staff_reset(client, event)
    json_object(await cancel_as_host(client, event))

    assert (await delete(client, event.public_id, event.host)).status_code == 204


# ---- unpaid pass orders ------------------------------------------------------------------


@pytest.mark.parametrize("status", ["pending", "payment_failed"])
async def test_an_event_cant_be_deleted_until_its_unpaid_orders_are_released(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, status: str
):
    staff = await create_staff()
    lan = await lan_starting(DAY)
    lan_pass = await add_tier(lan)
    if status == "pending":
        order = await order_up_to_payment(client, fake_stripe, lan_pass)
    else:
        order = await order_with_status(client, fake_stripe, lan_pass, status)

    assert refusal(await delete(client, lan.event_id, staff)) == (409, UNRELEASED)
    # Past its 30 minutes, but its Stripe payment is still open.
    await age_order(order.id, minutes=600)
    assert refusal(await delete(client, lan.event_id, staff)) == (409, UNRELEASED)
    assert await order_status(client, order.id) == status

    assert await expire_stale_holds(app.state.stripe) == 1
    assert (await delete(client, lan.event_id, staff)).status_code == 204


async def test_a_cancel_stripe_couldnt_finish_holds_up_the_delete(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    owner = await create_account("host")
    lan = await lan_starting(DAY, owner=owner)
    await order_up_to_payment(client, fake_stripe, await add_tier(lan))
    fake_stripe.down = True
    json_object(await cancel(client, lan.event_id, owner))
    fake_stripe.down = False

    assert refusal(await delete(client, lan.event_id, owner)) == (409, UNRELEASED)

    assert await expire_stale_holds(app.state.stripe) == 1
    assert (await delete(client, lan.event_id, owner)).status_code == 204


@pytest.mark.parametrize("first", ["order", "delete"])
async def test_a_pass_ordered_as_its_event_is_deleted(client: httpx.AsyncClient, first: str):
    staff = await create_staff()
    lan = await lan_starting(DAY)
    lan_pass = await add_tier(lan)

    async def start(what: str) -> asyncio.Task[httpx.Response]:
        request = (
            order_pass(client, lan_pass) if what == "order" else delete(client, lan.event_id, staff)
        )
        return asyncio.create_task(request)

    async with rows_held(select(Events).where(Events.id == lan.event_id)):
        started = await start(first)
        await requests_waiting(1)
        then = await start("delete" if first == "order" else "order")
        await requests_waiting(2)
    outcomes = [await started, await then]

    if first == "order":
        assert outcomes[0].status_code == 200, outcomes[0].text
        assert refusal(outcomes[1]) == (409, UNRELEASED)
    else:
        assert outcomes[0].status_code == 204, outcomes[0].text
        assert refusal(outcomes[1]) == (
            404,
            "This event was deleted, so its passes are no longer on sale.",
        )


# ---- staff -------------------------------------------------------------------------------


async def deletes_logged() -> list[tuple[str, object]]:
    async with AsyncSessionLocal() as db:
        rows = await db.scalars(select(AdminAuditLog).where(AdminAuditLog.action == "event_delete"))
        return [(row.admin_email, row.details) for row in rows]


async def test_a_staff_delete_is_logged_and_everyone_in_the_event_is_told(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    event = await create_event(team_size=2)
    [entry] = await add_entries(event, 1)
    admin = await add_event_admin(client, event)
    event_id = (await stored_event(event.public_id)).id

    deleted = await delete(client, event_id, staff)

    assert deleted.status_code == 204, deleted.text
    assert await is_stored(event_id, event.public_id) == (False, False)
    about = about_event(event)
    assert await deletes_logged() == [(staff.email, about)]
    for account in (*entry.team.players, admin):
        assert (await notifications(client, account))["event_deleted"] == about
    # The owner was also told that the admin joined.
    assert (await notifications(client, event.host))["event_deleted"] == about


async def test_a_listed_events_owner_is_told_when_staff_delete_it(client: httpx.AsyncClient):
    owner, staff = await create_account("host"), await create_staff(can_manage_money=False)
    lan = await lan_starting(DAY, owner=owner, name="Frag Fest")

    assert (await delete(client, lan.event_id, staff)).status_code == 204

    about = {"event_id": str(lan.event_id), "event_name": "Frag Fest"}
    assert await notifications(client, owner) == {"event_deleted": about}
    assert await deletes_logged() == [(staff.email, about)]


async def test_an_owners_own_delete_isnt_logged_or_announced(client: httpx.AsyncClient):
    event = await create_event(team_size=2)
    [entry] = await add_entries(event, 1)
    json_object(await cancel_as_host(client, event))

    assert (await delete(client, event.public_id, event.host)).status_code == 204

    assert await deletes_logged() == []
    assert set(await notifications(client, entry.team.captain)) == {"event_cancelled"}


# ---- canDelete ---------------------------------------------------------------------------


async def hosted_in(client: httpx.AsyncClient, state: str) -> HostedEvent:
    match state:
        case "open" | "cancelled":
            event = await create_event(team_size=2)
        case "cancelled after it was live":
            event, _ = await live_event(client)
        case "took entry fees" | "took entry fees, then cancelled":
            event = await create_event(team_size=2, entry_fee_cents=500)
            await add_entries(event, 1)
        case _:
            raise ValueError(state)
    if "cancelled" in state:
        json_object(await cancel_as_host(client, event))
    return event


async def account_of(client: httpx.AsyncClient, event: HostedEvent, who: str) -> Account:
    match who:
        case "owner":
            return event.host
        case "staff":
            return await create_staff(can_manage_money=False)
        case "money staff":
            return await create_staff()
        case _:
            return await create_account()


@pytest.mark.parametrize(
    ("state", "who", "allowed"),
    [
        ("open", "owner", False),
        ("open", "staff", True),
        ("open", "stranger", False),
        ("cancelled", "owner", True),
        ("cancelled", "staff", True),
        ("cancelled", "stranger", False),
        ("cancelled after it was live", "owner", False),
        ("cancelled after it was live", "staff", True),
        ("took entry fees", "money staff", False),
        ("took entry fees, then cancelled", "owner", False),
        ("took entry fees, then cancelled", "money staff", False),
    ],
)
async def test_can_delete_says_whether_the_delete_would_work(
    client: httpx.AsyncClient, state: str, who: str, allowed: bool
):
    event = await hosted_in(client, state)
    account = await account_of(client, event, who)

    shown = (await event_page(client, event, account))["canDelete"]
    deleted = await client.delete(f"/brackets/{event.public_id}", headers=account.headers)

    assert (shown, deleted.status_code == 204) == (allowed, allowed), deleted.text
    if not allowed:
        assert (await event_page(client, event))["canDelete"] is False


async def test_can_delete_waits_for_unpaid_pass_orders(client: httpx.AsyncClient):
    event, staff = await create_event(), await create_staff()
    lan = Lan((await stored_event(event.public_id)).id, event.public_id)
    lan_pass = await add_tier(lan)
    assert (await event_page(client, event, staff))["canDelete"] is True

    await place_order(client, lan_pass)

    assert (await event_page(client, event, staff))["canDelete"] is False


@pytest.mark.parametrize(
    ("who", "allowed"), [("owner", False), ("staff", False), ("money staff", True)]
)
async def test_only_money_staff_are_shown_and_can_delete_a_listed_lans_bracket(
    client: httpx.AsyncClient, who: str, allowed: bool
):
    owner, staff = await create_account("host"), await create_staff(can_manage_money=False)
    lan = await lan_starting(DAY, days=3, owner=owner)
    await add_tier(lan, requires_team=True, team_size=4)
    settings: dict[str, Any] = {"starts_at": (clock.now() + timedelta(hours=30)).isoformat()}
    public_id = json_object(await create_bracket(client, staff, lan, **settings), 201)["public_id"]
    account = {"owner": owner, "staff": staff}.get(who) or await create_staff()

    shown = (await event_page(client, public_id, account))["canDelete"]
    deleted = await client.delete(f"/brackets/{public_id}", headers=account.headers)

    assert (shown, deleted.status_code) == (allowed, 204 if allowed else 404)
    assert await is_stored(lan.event_id, public_id) == (True, not allowed)
    assert await lan_stage(client, lan) == "upcoming"


async def test_staff_can_cancel_then_delete_an_event_with_entrants(client: httpx.AsyncClient):
    event, staff = await create_event(team_size=2), await create_staff(can_manage_money=False)
    await add_entries(event, 2)
    json_object(await cancel_as_staff(client, event, staff))

    assert (await delete(client, event.public_id, staff)).status_code == 204
