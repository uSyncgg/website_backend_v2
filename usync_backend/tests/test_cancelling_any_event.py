import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.admin import AdminAuditLog
from app.models.host_data import Events
from app.models.users import UsersParent
from app.services.pass_holds import expire_stale_holds
from main import app
from tests.support.accounts import Account, create_account, create_staff
from tests.support.event_drafts import LISTED_TOURNAMENT, publish_draft, start_draft
from tests.support.event_records import stored_event
from tests.support.fake_resend import FakeResend
from tests.support.fake_stripe import FakeStripe
from tests.support.fake_supabase import FakeSupabase
from tests.support.hosted_events import (
    HostedEvent,
    add_entry,
    assert_holds_no_money,
    create_event,
    create_team,
    event_page,
    invite_event_admin,
)
from tests.support.listed_brackets import (
    ListedBracket,
    add_listed_entrant,
    create_bracket,
    list_entrants,
)
from tests.support.listings import create_wager
from tests.support.locks import requests_waiting, rows_held
from tests.support.notifications import about_event, notifications
from tests.support.outside_services import OutsideServices
from tests.support.passes import (
    Lan,
    add_tier,
    buy_pass,
    create_lan,
    order_pass,
    order_status,
    order_up_to_payment,
    place_order,
    refund_in_full,
    slots_taken,
    start_payment,
    stripe_confirms_payment,
)
from tests.support.responses import json_object
from tests.support.wallets import WalletBalances, wallet_balances

# One cancel covers everything in an event, listed or hosted, and can't be undone. Time passes by
# dating events around the real now (ADR backend-0006).

DAY = timedelta(days=1)

CONTACT_USYNC = "This event has started, so only uSync can cancel it. Contact uSync support."


async def lan_starting(starts_in: timedelta, *, days: int = 1, **fields: Any) -> Lan:
    """A listed Halo LAN in UTC, lasting this many days."""

    starts_at = clock.now() + starts_in
    return await create_lan(
        first_day=starts_at.date(),
        last_day=starts_at.date() + (days - 1) * DAY,
        start_time=starts_at.time(),
        timezone="UTC",
        **fields,
    )


async def cancel(client: httpx.AsyncClient, event_id: object, account: Account) -> httpx.Response:
    return await client.post(f"/events/{event_id}/cancel", headers=account.headers)


async def staff_cancel(
    client: httpx.AsyncClient, event_id: object, staff: Account
) -> httpx.Response:
    return await client.post(
        f"/admin/events/{event_id}/cancel",
        json={"reason": "The venue closed"},
        headers=staff.headers,
    )


async def lan_stage(client: httpx.AsyncClient, lan: Lan) -> str:
    page = json_object(await client.get(f"/events/lans/{lan.slug}/information"))
    stage: str = page["stage"]
    return stage


async def test_an_owner_cancels_their_upcoming_lan(client: httpx.AsyncClient):
    owner = await create_account("host")
    lan = await lan_starting(DAY, owner=owner)

    cancelled = json_object(await cancel(client, lan.event_id, owner))

    assert cancelled["id"] == str(lan.event_id)
    assert datetime.fromisoformat(cancelled["cancelledAt"]) <= clock.now()
    assert await lan_stage(client, lan) == "cancelled"


async def test_an_owner_cancels_the_listed_tournament_they_published(client: httpx.AsyncClient):
    host = await create_account("host")
    draft = LISTED_TOURNAMENT | {"hostProfile": host.profile_public_id}
    published = json_object(
        await publish_draft(client, host, await start_draft(client, host, **draft))
    )

    json_object(await cancel(client, published["id"], host))

    page = json_object(await client.get(f"/events/tournaments{published['path']}/information"))
    assert page["stage"] == "cancelled"


@pytest.mark.parametrize(
    ("starts_in", "days", "stage"),
    [(-DAY, 3, "underway"), (-5 * DAY, 1, "complete")],
    ids=["underway", "completed"],
)
async def test_only_staff_can_cancel_a_listed_event_that_has_started(
    client: httpx.AsyncClient, starts_in: timedelta, days: int, stage: str
):
    owner, staff = await create_account("host"), await create_staff(can_manage_money=False)
    lan = await lan_starting(starts_in, days=days, owner=owner)

    refused = await cancel(client, lan.event_id, owner)

    assert (refused.status_code, refused.json()["detail"]) == (409, CONTACT_USYNC)
    assert await lan_stage(client, lan) == stage

    json_object(await staff_cancel(client, lan.event_id, staff))

    assert await lan_stage(client, lan) == "cancelled"


async def audit_log() -> list[tuple[str, object]]:
    async with AsyncSessionLocal() as db:
        rows = await db.scalars(select(AdminAuditLog).where(AdminAuditLog.action == "event_cancel"))
        return [(row.admin_email, row.details) for row in rows]


async def test_nobody_but_its_owner_can_cancel_a_listed_event(client: httpx.AsyncClient):
    lan = await lan_starting(DAY, owner=await create_account("host"))
    unowned = await lan_starting(DAY)
    others = [await create_account("host"), await create_staff()]

    for account in others:
        for event_id in (lan.event_id, unowned.event_id):
            refused = await cancel(client, event_id, account)
            assert (refused.status_code, refused.json()["detail"]) == (404, "Event not found.")

    assert [await lan_stage(client, each) for each in (lan, unowned)] == ["upcoming"] * 2


async def test_only_events_can_be_cancelled(client: httpx.AsyncClient):
    owner, staff = await create_account("host"), await create_staff()
    platform = await create_wager(
        owner=owner,
        name="Cash Matches",
        path="/cash-matches",
        game="Halo",
        details=[],
        url="https://wagers.example.com",
        header_img="header.webp",
        banner_img="banner.webp",
        verified=False,
    )

    for event_id in (platform, uuid.uuid4(), "evt-unknown"):
        assert (await cancel(client, event_id, owner)).status_code == 404
        assert (await staff_cancel(client, event_id, staff)).status_code == 404


# ---- who's told ------------------------------------------------------------------------


async def test_a_listed_events_owner_is_told_when_staff_cancel_it(client: httpx.AsyncClient):
    owner, staff = await create_account("host"), await create_staff(can_manage_money=False)
    lan = await lan_starting(DAY, owner=owner, name="Frag Fest")

    json_object(await staff_cancel(client, lan.event_id, staff))

    about = {"event_id": str(lan.event_id), "event_name": "Frag Fest"}
    assert await notifications(client, owner) == {"event_cancelled": about | {"reason": "admin"}}
    assert await audit_log() == [(staff.email, about | {"reason": "The venue closed"})]


async def test_a_listed_events_owner_isnt_told_of_their_own_cancel(client: httpx.AsyncClient):
    owner = await create_account("host")
    lan = await lan_starting(DAY, owner=owner)

    json_object(await cancel(client, lan.event_id, owner))

    assert await notifications(client, owner) == {}


async def test_staff_cancel_a_lan_while_its_owner_deletes_their_account(
    client: httpx.AsyncClient, outside_services: OutsideServices
):
    outside_services.allow("supabase.invalid", FakeSupabase())
    owner, staff = await create_account("host"), await create_staff()
    lan = await lan_starting(DAY, owner=owner)

    # The cancel gets the event first, then tells the owner, whose account is being deleted.
    async with rows_held(select(Events).where(Events.id == lan.event_id)):
        cancelling = asyncio.create_task(staff_cancel(client, lan.event_id, staff))
        await requests_waiting(1)
        deleting = asyncio.create_task(client.delete("/users/me", headers=owner.headers))
        await requests_waiting(2)
    cancelled, deleted = await asyncio.gather(cancelling, deleting)

    assert (cancelled.status_code, deleted.status_code) == (200, 204)
    assert await lan_stage(client, lan) == "cancelled"


# ---- hosted events ---------------------------------------------------------------------

CancelHosted = Callable[[httpx.AsyncClient, HostedEvent], Awaitable[httpx.Response]]


async def by_event_id(client: httpx.AsyncClient, event: HostedEvent) -> httpx.Response:
    return await cancel(client, (await stored_event(event.public_id)).id, event.host)


async def by_public_id(client: httpx.AsyncClient, event: HostedEvent) -> httpx.Response:
    return await cancel(client, event.public_id, event.host)


async def by_bracket_route(client: httpx.AsyncClient, event: HostedEvent) -> httpx.Response:
    return await client.post(f"/brackets/{event.public_id}/cancel", headers=event.host.headers)


@pytest.mark.parametrize("cancel_hosted", [by_event_id, by_public_id, by_bracket_route])
async def test_every_route_cancels_a_hosted_event_the_same(
    client: httpx.AsyncClient, cancel_hosted: CancelHosted
):
    event = await create_event(team_size=2, entry_fee_cents=1250, guarantee_cents=20_000)
    team = await create_team(2)
    await add_entry(event, team)

    assert json_object(await cancel_hosted(client, event))["id"] == event.public_id

    page = await event_page(client, event)
    assert (page["stage"], page["money"]["cancelReason"]) == ("cancelled", "host")
    assert await wallet_balances(client, team.captain) == WalletBalances(deposited=2500)
    assert await wallet_balances(client, event.host) == WalletBalances(deposited=20_000)
    await assert_holds_no_money(event)
    about = about_event(event)
    assert await notifications(client, team.captain) == {
        "event_cancelled": about | {"reason": "host"},
        "entry_refunded": about | {"amount_cents": 2500},
    }
    assert await notifications(client, event.host) == {
        "event_cancelled": about | {"reason": "host"}
    }


# ---- cancelling again ------------------------------------------------------------------


async def test_cancelling_again_changes_and_sends_nothing(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    owner = await create_account("host")
    lan = await lan_starting(DAY, owner=owner)
    await buy_pass(client, fake_stripe, await add_tier(lan))
    first = json_object(await staff_cancel(client, lan.event_id, await create_staff()))
    told, logged, emailed = (
        await client.get("/notifications", headers=owner.headers),
        await audit_log(),
        list(fake_resend.emails),
    )

    # Without money access too: nothing is left for it to protect.
    for staff in (await create_staff(), await create_staff(can_manage_money=False)):
        assert json_object(await staff_cancel(client, lan.event_id, staff)) == first
    assert json_object(await cancel(client, lan.event_id, owner)) == first

    assert (await client.get("/notifications", headers=owner.headers)).json() == told.json()
    assert await audit_log() == logged
    assert fake_resend.emails == emailed


# ---- a listed LAN with a staff-built bracket -------------------------------------------


async def lan_with_bracket(
    client: httpx.AsyncClient, owner: Account, staff: Account
) -> tuple[Lan, ListedBracket]:
    """Its bracket is a draft with 2 entrants."""

    lan = await create_lan(owner=owner, host=owner)
    await add_tier(lan, tier_name="Team", requires_team=True, team_size=4)
    public_id = json_object(await create_bracket(client, staff, lan), 201)["public_id"]
    for name in ("Alpha", "Bravo"):
        entrants = (await add_listed_entrant(client, staff, lan, name))["entrants"]
    return lan, ListedBracket(public_id, staff, [entrant["id"] for entrant in entrants])


@pytest.mark.parametrize("route", ["event", "bracket", "staff by event", "staff by bracket"])
async def test_cancelling_a_lan_cancels_its_bracket_too(client: httpx.AsyncClient, route: str):
    owner, admin, staff = await create_account("host"), await create_account(), await create_staff()
    lan, bracket = await lan_with_bracket(client, owner, staff)
    json_object(await invite_event_admin(client, bracket, owner, admin))
    json_object(
        await client.put(
            f"/brackets/{bracket.public_id}/bracket",
            json={"seeds": bracket.seeds},
            headers=staff.headers,
        )
    )

    match route:
        case "event":
            cancelled = await cancel(client, lan.event_id, owner)
        case "bracket":
            cancelled = await client.post(
                f"/brackets/{bracket.public_id}/cancel", headers=owner.headers
            )
        case "staff by event":
            cancelled = await staff_cancel(client, lan.event_id, staff)
        case _:
            cancelled = await staff_cancel(client, bracket.public_id, staff)

    assert json_object(cancelled)["id"] == bracket.public_id
    assert await lan_stage(client, lan) == "cancelled"
    assert (await event_page(client, bracket))["stage"] == "cancelled"
    entrants_url = f"/admin/passes/events/{lan.event_id}/bracket/entrants"
    refused = [
        await client.post(f"/brackets/{bracket.public_id}/bracket/publish", headers=staff.headers),
        await client.post(
            f"/brackets/{bracket.public_id}/delays",
            json={"startsAt": "2030-01-01T19:00:00Z"},
            headers=staff.headers,
        ),
        await client.post(
            entrants_url, json={"name": "Charlie", "gamertags": []}, headers=staff.headers
        ),
        await client.patch(
            f"{entrants_url}/{bracket.seeds[0]}", json={"name": "Delta"}, headers=staff.headers
        ),
        await client.delete(f"{entrants_url}/{bracket.seeds[0]}", headers=staff.headers),
    ]
    assert [(response.status_code, response.json()["detail"]) for response in refused] == [
        (409, "This event was cancelled.")
    ] * len(refused)
    # Staff can still look back at who was entered.
    entrants = json_object(await list_entrants(client, staff, lan))["entrants"]
    assert {entrant["name"] for entrant in entrants} == {"Alpha", "Bravo"}


async def test_a_lan_cannot_be_cancelled_through_its_bracket_once_it_has_started(
    client: httpx.AsyncClient,
):
    owner = await create_account("host")
    lan, bracket = await lan_with_bracket(client, owner, await create_staff())
    await start_lan(lan)

    refused = await client.post(f"/brackets/{bracket.public_id}/cancel", headers=owner.headers)

    assert (refused.status_code, refused.json()["detail"]) == (409, CONTACT_USYNC)
    assert await lan_stage(client, lan) == "underway"


async def start_lan(lan: Lan) -> None:
    async with AsyncSessionLocal.begin() as db:
        event = await db.get_one(Events, lan.event_id)
        event.starts_at = clock.now() - DAY


async def test_a_cancelled_lan_cant_have_a_bracket(client: httpx.AsyncClient):
    owner, staff = await create_account("host"), await create_staff()
    lan = await lan_starting(DAY, owner=owner)
    await add_tier(lan, requires_team=True, team_size=4)
    json_object(await cancel(client, lan.event_id, owner))

    refused = await create_bracket(client, staff, lan)

    assert (refused.status_code, refused.json()["detail"]) == (
        409,
        "This LAN was cancelled, so it can't have a bracket.",
    )
    assert await lan_stage(client, lan) == "cancelled"


# ---- passes ----------------------------------------------------------------------------


CANCELLED_SALES = "This event was cancelled, so its passes are no longer on sale."


async def test_unpaid_orders_are_closed_and_cant_be_paid(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    owner = await create_account("host")
    lan = await lan_starting(DAY, owner=owner)
    lan_pass = await add_tier(lan)
    paying = await order_up_to_payment(client, fake_stripe, lan_pass)
    not_started = await place_order(client, lan_pass)

    json_object(await cancel(client, lan.event_id, owner))

    assert paying.payment_intent["status"] == "canceled"
    for order_id in (paying.id, not_started):
        assert await order_status(client, order_id) == "canceled"
        refused = await start_payment(client, order_id)
        assert (refused.status_code, refused.json()["detail"]) == (409, CANCELLED_SALES)
    assert await held_passes(client, lan) == 0


async def held_passes(client: httpx.AsyncClient, lan: Lan) -> int:
    staff = await create_staff(can_manage_money=False)
    page = json_object(
        await client.get(f"/admin/passes/events/{lan.event_id}", headers=staff.headers)
    )
    return sum(tier["held"] for tier in page["pass_tiers"])


async def test_a_stripe_outage_doesnt_stop_a_cancel_and_the_next_sweep_finishes_it(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    owner = await create_account("host")
    lan = await lan_starting(DAY, owner=owner)
    other_pass = await add_tier(await lan_starting(DAY))
    order = await order_up_to_payment(client, fake_stripe, await add_tier(lan))
    elsewhere = await order_up_to_payment(client, fake_stripe, other_pass)
    fake_stripe.down = True

    json_object(await cancel(client, lan.event_id, owner))

    assert await lan_stage(client, lan) == "cancelled"
    assert await order_status(client, order.id) == "pending"

    fake_stripe.down = False
    assert await expire_stale_holds(app.state.stripe) == 1

    assert order.payment_intent["status"] == "canceled"
    assert await order_status(client, order.id) == "canceled"
    assert await order_status(client, elsewhere.id) == "pending"
    assert (await slots_taken(client, other_pass)).tier == 1


async def test_a_payment_that_lands_after_the_cancel_is_recorded_and_staff_are_told(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    owner = await create_account("host")
    lan = await lan_starting(DAY, owner=owner, name="Frag Fest")
    order = await order_up_to_payment(client, fake_stripe, await add_tier(lan))
    order.payment_intent["status"] = "processing"

    json_object(await cancel(client, lan.event_id, owner))
    # Stripe won't cancel it, so its hold stays for the payment to land on.
    assert await expire_stale_holds(app.state.stripe) == 0
    assert await order_status(client, order.id) == "pending"
    assert staff_emails(fake_resend) == []

    await stripe_confirms_payment(client, order)

    assert await order_status(client, order.id) == "paid"
    [email] = staff_emails(fake_resend)
    assert email["subject"] == "Refund a pass payment in Stripe"
    for part in ("Frag Fest", order.id, order.payment_intent["id"], "the event was cancelled"):
        assert part in email["html"]


def staff_emails(fake_resend: FakeResend) -> list[dict[str, Any]]:
    return [email for email in fake_resend.emails if "Refund" in email["subject"]]


async def test_staff_get_one_email_about_every_paid_pass(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    owner = await create_account("host")
    lan = await lan_starting(DAY, owner=owner, name="Frag & Fest")
    regular, vip = (
        await add_tier(lan, tier_name="Regular", price_cents=2500),
        await add_tier(lan, tier_name="VIP", price_cents=100_000),
    )
    for lan_pass in (regular, regular, vip):
        await buy_pass(client, fake_stripe, lan_pass)
    await refund_in_full(client, await buy_pass(client, fake_stripe, vip))
    await place_order(client, vip)

    json_object(await cancel(client, lan.event_id, owner))

    [email] = staff_emails(fake_resend)
    # Two at $26.25 and one at $1,050.00, with the 5% platform fee.
    for part in (
        "Frag &amp; Fest",
        "<strong>paid passes:</strong> 3<",
        "$1,102.50",
        f"https://www.usync.gg/admin/passes/{lan.event_id}",
    ):
        assert part in email["html"]


async def test_staff_get_no_email_if_no_pass_is_paid(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    owner = await create_account("host")
    lan = await lan_starting(DAY, owner=owner)
    lan_pass = await add_tier(lan)
    await refund_in_full(client, await buy_pass(client, fake_stripe, lan_pass))
    await place_order(client, lan_pass)

    json_object(await cancel(client, lan.event_id, owner))

    assert staff_emails(fake_resend) == []


async def test_a_payment_landing_while_staff_cancel_is_in_their_email(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend
):
    owner = await create_account("host")
    lan = await lan_starting(DAY, owner=owner)
    order = await order_up_to_payment(client, fake_stripe, await add_tier(lan))
    staff = await create_staff(can_manage_money=False)

    # The cancel finds no money, then waits to tell the owner while the payment lands.
    async with rows_held(select(UsersParent).where(UsersParent.id == owner.id)):
        cancelling = asyncio.create_task(staff_cancel(client, lan.event_id, staff))
        await requests_waiting(1)
        await stripe_confirms_payment(client, order)
        assert staff_emails(fake_resend) == []
    json_object(await cancelling)

    [email] = staff_emails(fake_resend)
    assert "<strong>paid passes:</strong> 1<" in email["html"]


@pytest.mark.parametrize("first", ["order", "cancel"])
async def test_an_order_placed_as_its_event_is_cancelled_is_never_left_open(
    client: httpx.AsyncClient, first: str
):
    owner = await create_account("host")
    lan = await lan_starting(DAY, owner=owner)
    lan_pass = await add_tier(lan)

    async with rows_held(select(Events).where(Events.id == lan.event_id)):
        if first == "order":
            ordering = asyncio.create_task(order_pass(client, lan_pass))
            await requests_waiting(1)
            cancelling = asyncio.create_task(cancel(client, lan.event_id, owner))
        else:
            cancelling = asyncio.create_task(cancel(client, lan.event_id, owner))
            await requests_waiting(1)
            ordering = asyncio.create_task(order_pass(client, lan_pass))
        await requests_waiting(2)
    ordered, cancelled = await asyncio.gather(ordering, cancelling)

    json_object(cancelled)
    if ordered.status_code == 200:
        assert await order_status(client, ordered.json()["pass_order_id"]) == "canceled"
    else:
        assert (ordered.status_code, ordered.json()["detail"]) == (409, CANCELLED_SALES)
    assert await held_passes(client, lan) == 0


async def test_a_cancelled_lan_stays_in_the_passes_tab_until_its_paid_passes_are_refunded(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    owner, staff = await create_account("host"), await create_staff()
    lan = await lan_starting(DAY, owner=owner, name="Frag Fest")
    lan_pass = await add_tier(lan)
    orders = [await buy_pass(client, fake_stripe, lan_pass) for _ in range(2)]
    json_object(await cancel(client, lan.event_id, owner))

    shown = []
    for order in orders:
        shown.append(await passes_tab(client, staff))
        await refund_in_full(client, order)

    assert shown == [["Frag Fest"], ["Frag Fest"]]
    assert await passes_tab(client, staff) == []


async def passes_tab(client: httpx.AsyncClient, staff: Account) -> list[str]:
    tab = json_object(await client.get("/admin/passes/events", headers=staff.headers))
    return [event["name"] for event in tab["events"]]


# ---- listings and claims ---------------------------------------------------------------


@pytest.mark.parametrize("by", ["owner", "staff"])
async def test_a_cancelled_event_leaves_the_cached_listings_right_away(
    client: httpx.AsyncClient, by: str
):
    owner, staff = await create_account("host"), await create_staff()
    lan = await lan_starting(DAY, owner=owner, path="/frag-fest", verified=True)
    assert await cached_listings_with(client, lan) == {"game", "type", "sitemap"}

    if by == "owner":
        json_object(await cancel(client, lan.event_id, owner))
    else:
        json_object(await staff_cancel(client, lan.event_id, staff))

    assert await cached_listings_with(client, lan) == set()


async def cached_listings_with(client: httpx.AsyncClient, lan: Lan) -> set[str]:
    by_game = json_object(await client.get("/events/Halo/verified"))["lan_events"]
    by_type = json_object(await client.get("/events/lans/verified/event/type"))["lan_events"]
    sitemap = (await client.get("/sitemap.xml")).text
    shown = {
        "game": str(lan.event_id) in {listed["event_id"] for listed in by_game},
        "type": str(lan.event_id) in {listed["event_id"] for listed in by_type},
        "sitemap": lan.slug in sitemap,
    }
    return {listing for listing, has_it in shown.items() if has_it}


async def test_a_cancelled_listing_cant_be_claimed(client: httpx.AsyncClient):
    lan = await lan_starting(DAY)
    json_object(await staff_cancel(client, lan.event_id, await create_staff()))

    refused = await client.post(
        "/host/event-claims",
        data={
            "event_id": str(lan.event_id),
            "role": "organizer",
            "description": "I run this LAN at the same venue every year.",
            "contact_method": "discord",
            "contact": "fragfest",
        },
        files={"proof": ("proof.png", b"never read", "image/png")},
        headers=(await create_account("host")).headers,
    )

    assert (refused.status_code, refused.json()["detail"]) == (
        409,
        "This event was cancelled, so it can't be claimed.",
    )
