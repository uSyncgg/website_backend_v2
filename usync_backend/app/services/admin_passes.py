import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TypedDict

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.event_registration import (
    EventPassTiers,
    EventRegistrations,
    PassField,
    PassPools,
)
from app.models.host_data import LanEvents
from app.schemas.admin_passes import (
    AdminPassEventHeader,
    AdminPassEventOut,
    AdminPassEventsOut,
    AdminPassEventSummary,
    AdminPassOrder,
    AdminPassTier,
    AdminSharedPassCapacity,
)
from app.services import REGISTRATION_HOLD_MINUTES, RegistrationStatus
from app.services.registration_holds import UNPAID_HOLD_STATUSES

# Read-only queries behind the Staff Pass View. Pass tiers only ever belong to listed LANs, so
# "events that sell passes" means lan_events rows with at least one pass tier.

HEADER_COLUMNS = (
    LanEvents.event_id.label("id"),
    LanEvents.name,
    LanEvents.date,
    LanEvents.path,
)


async def get_pass_events(db: AsyncSession) -> AdminPassEventsOut:
    """
    Every published, non-archived listed LAN with at least one pass tier, by name.

    ::param db the read-only database session

    ::return the Passes tab rows
    """

    tier_counts = (
        select(EventPassTiers.event_id, func.count().label("tier_count"))
        .group_by(EventPassTiers.event_id)
        .subquery()
    )
    rows = await db.execute(
        select(*HEADER_COLUMNS, tier_counts.c.tier_count)
        .join(tier_counts, tier_counts.c.event_id == LanEvents.event_id)
        .where(LanEvents.archived.is_(False), LanEvents.status != "pending")
        .order_by(LanEvents.name, LanEvents.event_id)
    )
    headers = [dict(row) for row in rows.mappings()]
    capacities = await get_pass_capacities([header["id"] for header in headers], db)
    events = [
        AdminPassEventSummary.model_validate(header | event_totals(capacities[header["id"]]))
        for header in headers
    ]

    return AdminPassEventsOut(generated_at=datetime.now(UTC), events=events)


async def get_pass_event(
    event_id: uuid.UUID, status: RegistrationStatus, db: AsyncSession
) -> AdminPassEventOut:
    """
    One listed LAN's pass page. Unlike the Passes tab, archived and unpublished LANs are shown,
    so a link to one keeps working.

    ::param event_id the listed LAN's event id
    ::param status the pass order status to list (a chargeback is "refunded")
    ::param db the read-only database session

    ::return the pass page, or a 404 if the event is unknown or has no pass tiers
    """

    has_tiers = select(EventPassTiers.id).where(EventPassTiers.event_id == LanEvents.event_id)
    row = (
        (
            await db.execute(
                select(*HEADER_COLUMNS).where(LanEvents.event_id == event_id, has_tiers.exists())
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="No listed LAN with pass tiers has this id.")

    capacity = (await get_pass_capacities([event_id], db))[event_id]
    return AdminPassEventOut(
        generated_at=datetime.now(UTC),
        event=AdminPassEventHeader.model_validate(dict(row)),
        pass_tiers=capacity.pass_tiers,
        shared_pass_capacities=capacity.shared_pass_capacities,
        pass_orders=await get_pass_orders(event_id, status, db),
    )


@dataclass(frozen=True)
class EventPassCapacity:
    """One listed LAN's pass tiers and shared pass capacities with their counts."""

    pass_tiers: list[AdminPassTier]
    shared_pass_capacities: list[AdminSharedPassCapacity]


def remaining_of(capacity: int | None, paid: int, held: int) -> int | None:
    """None means unlimited. Never below 0, even if a capacity was lowered under what's sold."""

    return None if capacity is None else max(capacity - paid - held, 0)


async def get_pass_capacities(
    event_ids: Collection[uuid.UUID], db: AsyncSession
) -> dict[uuid.UUID, EventPassCapacity]:
    """
    Paid / Held / Remaining / Capacity for every pass tier and shared pass capacity of these
    listed LANs. Counted from pass orders: the stored sold counters also include holds that have
    expired but haven't been swept yet.

    ::param event_ids the listed LANs' event ids
    ::param db the read-only database session

    ::return each listed LAN's counts, by event id (LANs without pass tiers are left out)
    """

    # Matches hold_expired: an unpaid pass order holds its slot for REGISTRATION_HOLD_MINUTES.
    hold_start = func.timezone("utc", func.now()) - timedelta(minutes=REGISTRATION_HOLD_MINUTES)
    order_counts = (
        select(
            EventRegistrations.pass_tier_id,
            func.count().filter(EventRegistrations.payment_status == "paid").label("paid"),
            func.count()
            .filter(
                EventRegistrations.payment_status.in_(UNPAID_HOLD_STATUSES),
                EventRegistrations.created_at >= hold_start,
            )
            .label("held"),
        )
        .where(EventRegistrations.event_id.in_(event_ids))
        .group_by(EventRegistrations.pass_tier_id)
        .subquery()
    )
    tier_rows = await db.execute(
        select(
            EventPassTiers,
            func.coalesce(order_counts.c.paid, 0),
            func.coalesce(order_counts.c.held, 0),
        )
        .outerjoin(order_counts, order_counts.c.pass_tier_id == EventPassTiers.id)
        .where(EventPassTiers.event_id.in_(event_ids))
        .order_by(EventPassTiers.price_cents, EventPassTiers.tier_name)
    )
    tiers = [(tier, paid, held) for tier, paid, held in tier_rows.tuples()]
    shared_capacities = (
        await db.scalars(
            select(PassPools)
            .where(PassPools.event_id.in_(event_ids))
            .order_by(PassPools.name, PassPools.id)
        )
    ).all()

    shared_out: dict[uuid.UUID, AdminSharedPassCapacity] = {}
    for shared_capacity in shared_capacities:
        paid = sum(tier_paid for tier, tier_paid, _ in tiers if tier.pool_id == shared_capacity.id)
        held = sum(tier_held for tier, _, tier_held in tiers if tier.pool_id == shared_capacity.id)
        shared_out[shared_capacity.id] = AdminSharedPassCapacity(
            id=shared_capacity.id,
            name=shared_capacity.name,
            paid=paid,
            held=held,
            capacity=shared_capacity.capacity,
            remaining=max(shared_capacity.capacity - paid - held, 0),
        )

    capacities: dict[uuid.UUID, EventPassCapacity] = {}
    for tier, paid, held in tiers:
        remaining = remaining_of(tier.capacity, paid, held)
        shared = shared_out.get(tier.pool_id) if tier.pool_id is not None else None
        limited_by_shared_capacity = False
        if shared is not None and (remaining is None or shared.remaining < remaining):
            remaining = shared.remaining
            limited_by_shared_capacity = True
        event = capacities.setdefault(
            tier.event_id,
            EventPassCapacity(
                pass_tiers=[],
                shared_pass_capacities=[
                    shared_out[pool.id]
                    for pool in shared_capacities
                    if pool.event_id == tier.event_id
                ],
            ),
        )
        event.pass_tiers.append(
            AdminPassTier(
                id=tier.id,
                name=tier.tier_name,
                price_cents=tier.price_cents,
                team_size=tier.team_size,
                is_active=tier.is_active,
                paid=paid,
                held=held,
                capacity=tier.capacity,
                remaining=remaining,
                limited_by_shared_capacity=limited_by_shared_capacity,
                shared_pass_capacity_id=tier.pool_id,
                custom_field_labels=labels_by_key(tier.form_fields),
                player_field_labels=labels_by_key(tier.player_fields),
            )
        )
    return capacities


def labels_by_key(fields: list[PassField]) -> dict[str, str]:
    return {field["key"]: field["label"] for field in fields if "label" in field}


class EventTotals(TypedDict):
    total_paid: int
    total_capacity: int | None
    sold_out: bool


def event_totals(capacity: EventPassCapacity) -> EventTotals:
    """
    A listed LAN's headline numbers for the Passes tab. Inactive pass tiers' paid pass orders count,
    but their capacity doesn't, and they can't keep an event from being sold out.

    ::param capacity the listed LAN's pass tiers and shared pass capacities

    ::return total paid, total capacity (None if unlimited) and whether it's sold out
    """

    active_tiers = [tier for tier in capacity.pass_tiers if tier.is_active]
    active_shared_ids = {tier.shared_pass_capacity_id for tier in active_tiers}
    own_capacities = [
        tier.capacity for tier in active_tiers if tier.shared_pass_capacity_id is None
    ]
    shared_capacities = [
        shared.capacity
        for shared in capacity.shared_pass_capacities
        if shared.id in active_shared_ids
    ]
    limited_capacities = [
        tier_capacity for tier_capacity in own_capacities if tier_capacity is not None
    ]
    total_capacity = (
        sum(limited_capacities) + sum(shared_capacities)
        if len(limited_capacities) == len(own_capacities)
        else None
    )

    return EventTotals(
        total_paid=sum(tier.paid for tier in capacity.pass_tiers),
        total_capacity=total_capacity,
        # An event whose tiers are all inactive isn't selling, but nothing was sold out either.
        sold_out=bool(active_tiers) and all(tier.remaining == 0 for tier in active_tiers),
    )


async def get_pass_orders(
    event_id: uuid.UUID, status: RegistrationStatus, db: AsyncSession
) -> list[AdminPassOrder]:
    """
    The listed LAN's pass orders with this status, newest paid first. Only paid and refunded
    pass orders have a paid_at; the rest come after, newest placed first.

    ::param event_id the listed LAN's event id
    ::param status the pass order status to list (a chargeback is "refunded")
    ::param db the read-only database session

    ::return the pass orders
    """

    rows = await db.execute(
        select(
            EventRegistrations.id,
            EventRegistrations.pass_tier_id,
            EventPassTiers.tier_name.label("pass_tier"),
            EventRegistrations.team_name,
            EventRegistrations.contact_username,
            EventRegistrations.contact_email,
            EventRegistrations.org_twitter,
            EventRegistrations.player_info.label("players"),
            EventRegistrations.custom_fields.label("custom_field_answers"),
            EventRegistrations.paid_at,
            EventRegistrations.price_snapshot_cents.label("price_cents"),
            EventRegistrations.fee_snapshot_cents.label("platform_fee_cents"),
            EventRegistrations.total_snapshot_cents.label("total_cents"),
            EventRegistrations.payment_status.label("status"),
            EventRegistrations.stripe_payment_intent_id,
        )
        .join(EventPassTiers, EventPassTiers.id == EventRegistrations.pass_tier_id)
        .where(EventRegistrations.event_id == event_id, EventRegistrations.payment_status == status)
        .order_by(
            EventRegistrations.paid_at.desc().nulls_last(),
            EventRegistrations.created_at.desc(),
            EventRegistrations.id,
        )
    )
    return [AdminPassOrder.model_validate(dict(row)) for row in rows.mappings()]
