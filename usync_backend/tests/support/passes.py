import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import func, update

from app.core.db import AsyncSessionLocal
from app.models.event_registration import (
    EventPassTiers,
    EventRegistrations,
    PassField,
    PassPools,
)
from app.models.host_data import EventFormParent, LanEvents


@dataclass(frozen=True)
class Pass:
    """One pass tier of a LAN."""

    tier_id: uuid.UUID
    lan_slug: str


@dataclass(frozen=True)
class SlotsTaken:
    tier: int
    shared: int | None  # None if the tier has no shared pass capacity


async def create_pass(
    *,
    price_cents: int = 2500,
    capacity: int | None = None,
    shared_capacity: int | None = None,
    custom_fields: list[PassField] | None = None,
) -> Pass:
    """A spectator pass for its own new LAN."""

    lan_pass = Pass(tier_id=uuid.uuid4(), lan_slug=f"lan-{uuid.uuid4().hex[:12]}")
    event_id = uuid.uuid4()
    pool_id = uuid.uuid4() if shared_capacity is not None else None
    async with AsyncSessionLocal.begin() as db:
        db.add(EventFormParent(id=event_id, event_type="lan_events"))
        await db.flush()
        db.add(
            LanEvents(
                event_id=event_id,
                name="Test LAN",
                date="01/01/2030",
                location="Testville",
                url="https://example.com",
                status="approved",
                game="Halo",
                path=f"/{lan_pass.lan_slug}",
            )
        )
        if shared_capacity is not None:
            db.add(
                PassPools(id=pool_id, event_id=event_id, name="Shared", capacity=shared_capacity)
            )
            await db.flush()
        db.add(
            EventPassTiers(
                id=lan_pass.tier_id,
                event_id=event_id,
                host_email="host@example.com",
                tier_name="Spectator",
                price_cents=price_cents,
                capacity=capacity,
                pool_id=pool_id,
                requires_team=False,
                form_fields=custom_fields or [],
                team_size=1,
            )
        )
    return lan_pass


async def order_pass(
    client: httpx.AsyncClient,
    lan_pass: Pass,
    *,
    email: str | None = None,
    name: str | None = "Buyer",
    players: list[dict[str, Any]] | None = None,
    answers: dict[str, Any] | None = None,
) -> httpx.Response:
    """Orders as a new buyer, unless given an email."""

    return await client.post(
        "/event-registration/event-form-submission",
        json={
            "pass_tier_id": str(lan_pass.tier_id),
            "team_name": None,
            "contact_username": name,
            "contact_email": email or f"{uuid.uuid4().hex}@example.com",
            "player_info": players or [{"gamertag": "Buyer", "socials": {}}],
            "custom_fields": answers or {},
            "org_twitter": None,
        },
    )


async def slots_taken(client: httpx.AsyncClient, lan_pass: Pass) -> SlotsTaken:
    response = await client.get(f"/event-registration/event/{lan_pass.lan_slug}/passes")
    [tier] = response.json()
    return SlotsTaken(tier["sold_count"], tier["pool_sold_count"])


async def age_order(order_id: str, minutes: int) -> None:
    """Makes an order look like it was placed this long ago."""

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(EventRegistrations)
            .where(EventRegistrations.id == uuid.UUID(order_id))
            .values(created_at=func.timezone("utc", func.now()) - timedelta(minutes=minutes))
        )
