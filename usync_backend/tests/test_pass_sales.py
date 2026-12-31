import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import update

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.host_data import Events
from tests.support.completed_events import complete_event
from tests.support.event_records import stored_event
from tests.support.fake_resend import FakeResend
from tests.support.fake_stripe import FakeStripe
from tests.support.hosted_events import add_entries, cancel_as_host, create_event, live_event
from tests.support.locks import requests_waiting
from tests.support.passes import (
    Lan,
    Pass,
    add_tier,
    create_lan,
    order_pass,
    order_status,
    order_up_to_payment,
    place_order,
    start_payment,
    stripe_confirms_payment,
)
from tests.support.responses import json_list, json_object
from tests.support.whole_events import HONOLULU, KIRITIMATI

# Passes stop selling by themselves: tiers that need a team at the event's start time, the others
# once it's Completed, and all of them once it's cancelled. Time passes by dating events around the
# real now (ADR backend-0006).

Moment = Literal["before the start", "on the last day", "after the last day", "cancelled"]

HOUR, DAY = timedelta(hours=1), timedelta(days=1)

STARTED = "This event has started, so its team passes are no longer on sale."
OVER = "This event is over, so its passes are no longer on sale."
CANCELLED = "This event was cancelled, so its passes are no longer on sale."


@dataclass(frozen=True)
class Tiers:
    team: Pass
    spectator: Pass


async def add_tiers(event: Lan) -> Tiers:
    return Tiers(
        team=await add_tier(event, tier_name="Team", requires_team=True, team_size=4),
        spectator=await add_tier(event, tier_name="Spectator"),
    )


async def move_to(lan: Lan, moment: Moment) -> None:
    today = datetime.now(ZoneInfo(HONOLULU)).date()
    facts: dict[str, Any] = {
        "starts_at": clock.now() - 3 * DAY,
        "end_date": today,
        "timezone": HONOLULU,
    }
    match moment:
        case "before the start":
            facts |= {"starts_at": clock.now() + HOUR, "end_date": today + 3 * DAY}
        case "on the last day":
            pass
        case "after the last day":
            facts["timezone"] = KIRITIMATI
        case "cancelled":
            facts = {"cancelled_at": clock.now()}
    async with AsyncSessionLocal.begin() as db:
        await db.execute(update(Events).where(Events.id == lan.event_id).values(facts))


async def listed_tiers(client: httpx.AsyncClient, lan: Lan) -> set[str]:
    tiers = json_list(await client.get(f"/pass-orders/event/{lan.slug}/passes"))
    return {tier["tier_name"] for tier in tiers}


def refusal(response: httpx.Response) -> str | None:
    """Why the request was refused, or None if it went through."""

    if response.status_code == 200:
        return None
    assert response.status_code == 409, response.text
    detail: str = response.json()["detail"]
    return detail


async def order_refusals(client: httpx.AsyncClient, tiers: Tiers) -> tuple[str | None, str | None]:
    """What ordering a team pass and a spectator pass say."""

    team = await order_pass(client, tiers.team, team_name="Alpha")
    spectator = await order_pass(client, tiers.spectator)
    return refusal(team), refusal(spectator)


@pytest.mark.parametrize(
    ("moment", "on_sale", "refusals"),
    [
        ("before the start", {"Team", "Spectator"}, (None, None)),
        ("on the last day", {"Spectator"}, (STARTED, None)),
        ("after the last day", set(), (OVER, OVER)),
        ("cancelled", set(), (CANCELLED, CANCELLED)),
    ],
)
async def test_a_lans_passes_stop_selling_by_themselves(
    client: httpx.AsyncClient,
    moment: Moment,
    on_sale: set[str],
    refusals: tuple[str | None, str | None],
):
    lan = await create_lan()
    tiers = await add_tiers(lan)
    await move_to(lan, moment)

    assert await listed_tiers(client, lan) == on_sale
    assert await order_refusals(client, tiers) == refusals


@pytest.mark.parametrize("reopening", [False, True], ids=["first try", "reopening it"])
@pytest.mark.parametrize(
    ("moment", "refusals"),
    [
        ("before the start", (None, None)),
        ("on the last day", (STARTED, None)),
        ("after the last day", (OVER, OVER)),
        ("cancelled", (CANCELLED, CANCELLED)),
    ],
)
async def test_an_unpaid_order_cant_be_paid_once_its_tier_is_off_sale(
    client: httpx.AsyncClient,
    fake_stripe: FakeStripe,
    moment: Moment,
    refusals: tuple[str | None, str | None],
    reopening: bool,
):
    lan = await create_lan()
    tiers = await add_tiers(lan)
    team = await place_order(client, tiers.team, team_name="Alpha")
    spectator = await place_order(client, tiers.spectator)
    if reopening:
        for order_id in (team, spectator):
            assert (await start_payment(client, order_id)).status_code == 200
    await move_to(lan, moment)

    started = [await start_payment(client, order_id) for order_id in (team, spectator)]

    assert (refusal(started[0]), refusal(started[1])) == refusals
    assert len(fake_stripe.payment_intents) == (2 if reopening else refusals.count(None))


async def test_event_cancelled_while_its_payment_intent_is_created_cant_be_paid_for(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    lan = await create_lan()
    order_id = await place_order(client, await add_tier(lan))

    async def event_is_cancelled() -> None:
        await move_to(lan, "cancelled")

    fake_stripe.during_next_create = event_is_cancelled

    started = await start_payment(client, order_id)

    assert len(fake_stripe.payment_intents) == 1
    assert refusal(started) == CANCELLED


async def test_order_placed_while_its_event_is_being_cancelled_is_refused(
    client: httpx.AsyncClient,
):
    lan = await create_lan()
    lan_pass = await add_tier(lan)

    async with AsyncSessionLocal.begin() as cancelling:
        await cancelling.execute(
            update(Events).where(Events.id == lan.event_id).values(cancelled_at=clock.now())
        )
        order = asyncio.create_task(order_pass(client, lan_pass))
        await requests_waiting(1)

    assert refusal(await order) == CANCELLED


@pytest.mark.parametrize("moment", ["on the last day", "after the last day", "cancelled"])
async def test_a_payment_already_made_is_recorded_once_its_tier_is_off_sale(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, fake_resend: FakeResend, moment: Moment
):
    lan = await create_lan()
    tiers = await add_tiers(lan)
    order = await order_up_to_payment(
        client, fake_stripe, tiers.team, team_name="Alpha", email="buyer@example.com"
    )
    order.payment_intent["status"] = "succeeded"
    await move_to(lan, moment)

    # Before the webhook arrives, the buyer hears about their payment, not that sales are over.
    assert refusal(await start_payment(client, order.id)) == (
        "We're already processing your payment. Your receipt will be emailed to you."
    )

    await stripe_confirms_payment(client, order)

    # Emails first: reading the order's status would send any that are missing.
    [receipt] = [email for email in fake_resend.emails if "buyer@example.com" in email["to"]]
    assert receipt["subject"].startswith("Your pass is confirmed")
    assert await order_status(client, order.id) == "paid"


async def says_passes_on_sale(client: httpx.AsyncClient, lan: Lan) -> bool:
    page = json_object(await client.get(f"/events/lans/{lan.slug}/information"))
    on_sale: bool = page["passes_on_sale"]
    return on_sale


@pytest.mark.parametrize(
    ("moment", "team_tier_only", "with_spectators"),
    [
        ("before the start", True, True),
        ("on the last day", False, True),
        ("after the last day", False, False),
        ("cancelled", False, False),
    ],
)
async def test_a_lans_page_says_whether_any_pass_is_on_sale(
    client: httpx.AsyncClient, moment: Moment, team_tier_only: bool, with_spectators: bool
):
    team_lan, open_lan = await create_lan(), await create_lan()
    await add_tier(team_lan, tier_name="Team", requires_team=True, team_size=4)
    await add_tiers(open_lan)
    await move_to(team_lan, moment)
    await move_to(open_lan, moment)

    assert await says_passes_on_sale(client, team_lan) == team_tier_only
    assert await says_passes_on_sale(client, open_lan) == with_spectators


async def test_a_lan_without_tiers_or_with_them_switched_off_has_no_pass_on_sale(
    client: httpx.AsyncClient,
):
    lan = await create_lan(usync_pass=True)
    assert not await says_passes_on_sale(client, lan)

    await add_tier(lan, is_active=False)

    assert not await says_passes_on_sale(client, lan)


async def test_a_sold_out_pass_still_counts_as_on_sale(client: httpx.AsyncClient):
    lan = await create_lan()
    await place_order(client, await add_tier(lan, capacity=1))
    [tier] = json_list(await client.get(f"/pass-orders/event/{lan.slug}/passes"))
    assert tier["sold_count"] == tier["capacity"] == 1

    assert await says_passes_on_sale(client, lan)


async def add_tiers_to_hosted(public_id: str) -> Tiers:
    return await add_tiers(Lan(event_id=(await stored_event(public_id)).id, slug=public_id))


async def test_a_hosted_event_sells_team_passes_until_its_start_time_even_once_live(
    client: httpx.AsyncClient,
):
    early, _ = await live_event(client, starts_at=clock.now() + HOUR)
    started, _ = await live_event(client, starts_at=clock.now() - HOUR)

    assert await order_refusals(client, await add_tiers_to_hosted(early.public_id)) == (None, None)
    assert await order_refusals(client, await add_tiers_to_hosted(started.public_id)) == (
        STARTED,
        None,
    )


async def test_a_completed_or_cancelled_hosted_event_sells_no_passes(client: httpx.AsyncClient):
    # Before its payout, so it isn't a Past Event yet.
    completed = await create_event(guarantee_cents=1000)
    await complete_event(completed, await add_entries(completed, 2))
    cancelled = await create_event()
    assert (await cancel_as_host(client, cancelled)).status_code == 200

    assert await order_refusals(client, await add_tiers_to_hosted(completed.public_id)) == (
        OVER,
        OVER,
    )
    assert await order_refusals(client, await add_tiers_to_hosted(cancelled.public_id)) == (
        CANCELLED,
        CANCELLED,
    )
