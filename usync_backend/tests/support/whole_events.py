"""A whole event, listed or hosted: LANs dated around now, and cancelling and deleting by any id."""

from datetime import timedelta
from typing import Any

import httpx

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.host_data import Events
from tests.support.accounts import Account
from tests.support.passes import Lan, create_lan
from tests.support.responses import json_object

DAY = timedelta(days=1)

# Exactly 24 hours apart, so whenever a test runs, Honolulu's today is Kiritimati's yesterday.
HONOLULU, KIRITIMATI = "Pacific/Honolulu", "Pacific/Kiritimati"
# What an event with no timezone is in.
EASTERN = "America/New_York"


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
    client: httpx.AsyncClient, event_id: object, staff: Account, *, reason: str = "The venue closed"
) -> httpx.Response:
    return await client.post(
        f"/admin/events/{event_id}/cancel",
        json={"reason": reason},
        headers=staff.headers,
    )


async def lan_stage(client: httpx.AsyncClient, lan: Lan) -> str:
    page = json_object(await client.get(f"/events/lans/{lan.slug}/information"))
    stage: str = page["stage"]
    return stage


async def start_lan(lan: Lan) -> None:
    await start_in(lan.event_id, -DAY)


async def start_in(event_id: object, wait: timedelta) -> None:
    """Moves an event's start to that long from now, or ago. Its last day stays."""

    async with AsyncSessionLocal.begin() as db:
        event = await db.get_one(Events, event_id)
        event.starts_at = clock.now() + wait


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


async def delete(client: httpx.AsyncClient, event_id: object, account: Account) -> httpx.Response:
    return await client.delete(f"/events/{event_id}", headers=account.headers)
