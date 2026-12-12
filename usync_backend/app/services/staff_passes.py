import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TypedDict

from fastapi import HTTPException
from sqlalchemy import Subquery, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.event_registration import (
    EventPassTiers,
    EventRegistrations,
    PassField,
    PassPools,
)
from app.models.host_data import LanEvents
from app.schemas.staff_passes import (
    StaffPassEventHeader,
    StaffPassEventOut,
    StaffPassEventsOut,
    StaffPassEventSummary,
    StaffPassOrder,
    StaffPassTier,
    StaffSharedPassCapacity,
)
from app.services import PassOrderStatus
from app.services.listed_brackets import linked_bracket
from app.services.registration_holds import inside_pass_hold

# Read-only queries behind the Staff Pass View. Pass tiers only ever belong to listed LANs, so
# "events that sell passes" means lan_events rows with at least one pass tier.


async def get_pass_events(db: AsyncSession) -> StaffPassEventsOut:
    """
    Every published, non-archived listed LAN with at least one pass tier, by name.

    ::param db the read-only database session

    ::return the Passes tab rows
    """

    tier_count_query = (
        select(func.count(EventPassTiers.id))
        .where(EventPassTiers.event_id == LanEvents.event_id)
        .correlate(LanEvents)
        .scalar_subquery()
    )
    lans_with_tier_counts = (
        (
            await db.execute(
                select(LanEvents, tier_count_query)
                .where(
                    LanEvents.archived.is_(False),
                    LanEvents.status != "pending",
                    tier_count_query > 0,
                )
                .order_by(LanEvents.name, LanEvents.event_id)
            )
        )
        .tuples()
        .all()
    )
    counts = await get_pass_counts([lan.event_id for lan, _ in lans_with_tier_counts], db)
    events = [
        StaffPassEventSummary(
            id=lan.event_id,
            name=lan.name,
            date=lan.date,
            path=lan.path,
            tier_count=tier_count,
            **event_totals(counts[lan.event_id]),
        )
        for lan, tier_count in lans_with_tier_counts
    ]

    return StaffPassEventsOut(generated_at=datetime.now(UTC), events=events)


async def get_pass_event(
    event_id: uuid.UUID, status: PassOrderStatus, db: AsyncSession
) -> StaffPassEventOut:
    """
    One listed LAN's pass page. Unlike the Passes tab, archived and unpublished LANs are shown,
    so a link to one keeps working.

    ::param event_id the listed LAN's event id
    ::param status the pass order status to list (a chargeback is "refunded")
    ::param db the read-only database session

    ::return the pass page, or a 404 if the event is unknown or has no pass tiers
    """

    has_tiers = select(EventPassTiers.id).where(EventPassTiers.event_id == LanEvents.event_id)
    lan = await db.scalar(
        select(LanEvents).where(LanEvents.event_id == event_id, has_tiers.exists())
    )
    if lan is None:
        raise HTTPException(status_code=404, detail="No listed LAN with pass tiers has this id.")

    counts = (await get_pass_counts([event_id], db))[event_id]
    return StaffPassEventOut(
        generated_at=datetime.now(UTC),
        event=StaffPassEventHeader(id=lan.event_id, name=lan.name, date=lan.date, path=lan.path),
        pass_tiers=counts.pass_tiers,
        shared_pass_capacities=counts.shared_pass_capacities,
        pass_orders=await get_pass_orders(event_id, status, db),
        bracket=await linked_bracket(event_id, db),
    )


@dataclass(frozen=True)
class EventPassCounts:
    """One listed LAN's pass tiers and shared pass capacities with their counts."""

    pass_tiers: list[StaffPassTier]
    shared_pass_capacities: list[StaffSharedPassCapacity]


@dataclass(frozen=True)
class CountedTier:
    tier: EventPassTiers
    paid: int
    held: int


def remaining_of(capacity: int, paid: int, held: int) -> int:
    """Never below 0, even if a capacity was lowered under what's sold."""

    return max(capacity - paid - held, 0)


async def get_pass_counts(
    event_ids: Collection[uuid.UUID], db: AsyncSession
) -> dict[uuid.UUID, EventPassCounts]:
    """
    Paid / Held / Remaining / Capacity for every pass tier and shared pass capacity of these
    listed LANs. Counted from pass orders: the stored sold counters also include holds that have
    expired but haven't been swept yet.

    ::param event_ids the listed LANs' event ids
    ::param db the read-only database session

    ::return each listed LAN's counts, by event id
    """

    tiers = await get_counted_tiers(event_ids, db)
    shared_pass_capacities = await get_shared_pass_capacities(event_ids, db)
    return group_by_event(event_ids, tiers, shared_pass_capacities)


def pass_order_counts_by_tier(event_ids: Collection[uuid.UUID]) -> Subquery:
    return (
        select(
            EventRegistrations.pass_tier_id,
            func.count().filter(EventRegistrations.payment_status == "paid").label("paid"),
            func.count().filter(inside_pass_hold()).label("held"),
        )
        .where(EventRegistrations.event_id.in_(event_ids))
        .group_by(EventRegistrations.pass_tier_id)
        .subquery()
    )


async def get_counted_tiers(
    event_ids: Collection[uuid.UUID], db: AsyncSession
) -> list[CountedTier]:
    order_counts = pass_order_counts_by_tier(event_ids)
    rows = await db.execute(
        select(
            EventPassTiers,
            func.coalesce(order_counts.c.paid, 0),
            func.coalesce(order_counts.c.held, 0),
        )
        .outerjoin(order_counts, order_counts.c.pass_tier_id == EventPassTiers.id)
        .where(EventPassTiers.event_id.in_(event_ids))
        .order_by(EventPassTiers.price_cents, EventPassTiers.tier_name)
    )
    return [CountedTier(tier=tier, paid=paid, held=held) for tier, paid, held in rows.tuples()]


async def get_shared_pass_capacities(
    event_ids: Collection[uuid.UUID], db: AsyncSession
) -> Sequence[PassPools]:
    return (
        await db.scalars(
            select(PassPools)
            .where(PassPools.event_id.in_(event_ids))
            .order_by(PassPools.name, PassPools.id)
        )
    ).all()


def count_shared_pass_capacity(
    shared_pass_capacity: PassPools, tiers: list[CountedTier]
) -> StaffSharedPassCapacity:
    sharing_tiers = [tier for tier in tiers if tier.tier.pool_id == shared_pass_capacity.id]
    paid = sum(tier.paid for tier in sharing_tiers)
    held = sum(tier.held for tier in sharing_tiers)
    return StaffSharedPassCapacity(
        id=shared_pass_capacity.id,
        name=shared_pass_capacity.name,
        paid=paid,
        held=held,
        capacity=shared_pass_capacity.capacity,
        remaining=remaining_of(shared_pass_capacity.capacity, paid, held),
    )


def count_tier(
    counted: CountedTier, shared_pass_capacity: StaffSharedPassCapacity | None
) -> StaffPassTier:
    tier = counted.tier
    remaining = (
        None if tier.capacity is None else remaining_of(tier.capacity, counted.paid, counted.held)
    )
    limited_by_shared_capacity = False
    if shared_pass_capacity is not None and (
        remaining is None or shared_pass_capacity.remaining < remaining
    ):
        remaining = shared_pass_capacity.remaining
        limited_by_shared_capacity = True

    return StaffPassTier(
        id=tier.id,
        name=tier.tier_name,
        price_cents=tier.price_cents,
        team_size=tier.team_size,
        is_active=tier.is_active,
        paid=counted.paid,
        held=counted.held,
        capacity=tier.capacity,
        remaining=remaining,
        limited_by_shared_capacity=limited_by_shared_capacity,
        shared_pass_capacity_id=tier.pool_id,
        custom_field_labels=labels_by_key(tier.form_fields),
        player_field_labels=labels_by_key(tier.player_fields),
    )


def labels_by_key(fields: list[PassField]) -> dict[str, str]:
    return {field["key"]: field["label"] for field in fields if "label" in field}


def group_by_event(
    event_ids: Collection[uuid.UUID],
    tiers: list[CountedTier],
    shared_pass_capacities: Sequence[PassPools],
) -> dict[uuid.UUID, EventPassCounts]:
    counts = {
        event_id: EventPassCounts(pass_tiers=[], shared_pass_capacities=[])
        for event_id in event_ids
    }
    shared_pass_capacity_counts: dict[uuid.UUID, StaffSharedPassCapacity] = {}
    for shared_pass_capacity in shared_pass_capacities:
        counted = count_shared_pass_capacity(shared_pass_capacity, tiers)
        shared_pass_capacity_counts[shared_pass_capacity.id] = counted
        counts[shared_pass_capacity.event_id].shared_pass_capacities.append(counted)
    for tier in tiers:
        shared_pass_capacity_id = tier.tier.pool_id
        shared_pass_capacity_count = (
            None
            if shared_pass_capacity_id is None
            else shared_pass_capacity_counts[shared_pass_capacity_id]
        )
        counts[tier.tier.event_id].pass_tiers.append(count_tier(tier, shared_pass_capacity_count))
    return counts


class EventTotals(TypedDict):
    total_paid: int
    total_capacity: int | None
    sold_out: bool


def event_totals(counts: EventPassCounts) -> EventTotals:
    """
    A listed LAN's headline numbers for the Passes tab. Inactive pass tiers' paid pass orders count,
    but their capacity doesn't, and they can't keep an event from being sold out.

    ::param counts the listed LAN's pass tiers and shared pass capacities

    ::return total paid, total capacity (None if unlimited) and whether it's sold out
    """

    active_tiers = [tier for tier in counts.pass_tiers if tier.is_active]
    active_shared_pass_capacity_ids = {tier.shared_pass_capacity_id for tier in active_tiers}
    own_capacities = [
        tier.capacity for tier in active_tiers if tier.shared_pass_capacity_id is None
    ]
    shared_pass_capacity_sizes = [
        shared_pass_capacity.capacity
        for shared_pass_capacity in counts.shared_pass_capacities
        if shared_pass_capacity.id in active_shared_pass_capacity_ids
    ]
    limited_capacities = [
        tier_capacity for tier_capacity in own_capacities if tier_capacity is not None
    ]
    total_capacity = (
        sum(limited_capacities) + sum(shared_pass_capacity_sizes)
        if len(limited_capacities) == len(own_capacities)
        else None
    )

    return EventTotals(
        total_paid=sum(tier.paid for tier in counts.pass_tiers),
        total_capacity=total_capacity,
        # An event whose tiers are all inactive isn't selling, but nothing was sold out either.
        sold_out=bool(active_tiers) and all(tier.remaining == 0 for tier in active_tiers),
    )


async def get_pass_orders(
    event_id: uuid.UUID, status: PassOrderStatus, db: AsyncSession
) -> list[StaffPassOrder]:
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
    return [StaffPassOrder.model_validate(dict(row)) for row in rows.mappings()]
