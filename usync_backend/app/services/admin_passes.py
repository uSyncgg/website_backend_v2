import uuid
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.event_registration import EventPassTiers, EventRegistrations
from app.models.host_data import LanEvents
from app.schemas.admin_passes import (
    AdminPassEventHeader,
    AdminPassEventOut,
    AdminPassEventsOut,
    AdminPassEventSummary,
    AdminPassOrder,
)
from app.services import RegistrationStatus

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
    events = [AdminPassEventSummary.model_validate(dict(row)) for row in rows.mappings()]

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

    return AdminPassEventOut(
        generated_at=datetime.now(UTC),
        event=AdminPassEventHeader.model_validate(dict(row)),
        pass_orders=await get_pass_orders(event_id, status, db),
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
