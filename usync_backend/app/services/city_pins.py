import asyncio
import logging
import uuid
from datetime import timedelta
from typing import NamedTuple

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import AsyncSessionLocal
from app.models.address_lookup import AddressLookupSchedule
from app.models.host_data import Events, LanEvents
from app.services import address_lookup
from app.services import event_lifecycle as lifecycle
from app.services.address_lookup import AddressMatch, AddressSearchDown
from app.services.event_identity import lock_whole_events

logger = logging.getLogger(__name__)

# Pins for LANs published with a city entered by hand (lan_address): each waits here until its city
# is looked up. A pin goes on the city, or there's none if the city is unknown.
#
# This is a background job of its own, not part of the bracket sweeper, so a slow lookup can't hold
# up refunds and payouts. Nor does it use an advisory lock: that would mean keeping a transaction
# open during the lookup. The servers take turns through address_lookup_schedule instead.

# Nominatim allows a script that runs at regular intervals 4 requests a minute, from all servers
# together: https://operations.osmfoundation.org/policies/nominatim/
LOOKUP_INTERVAL = timedelta(seconds=15)
FIRST_RETRY_MINUTES = 1
LONGEST_RETRY_MINUTES = 60


class _WaitingLan(NamedTuple):
    event_id: uuid.UUID
    typed_address: str | None
    location: str


async def look_up_waiting_city() -> None:
    """
    One run of the job: looks up the city of one waiting LAN, unless another server just did or
    Nominatim is down and it's too soon to try again.
    """

    async with AsyncSessionLocal.begin() as db:
        lan = await _waiting_lan(db)
        failures = await _claim_lookup(db) if lan else None
    if lan is None or failures is None:
        return
    city, _, state = lan.location.rpartition(", ")
    try:
        match = await address_lookup.find_city(city, state)
    except AddressSearchDown:
        await _wait_longer(failures)
        return
    async with AsyncSessionLocal.begin() as db:
        await _save(lan, match, db)
        if failures:
            await db.execute(update(AddressLookupSchedule).values(sweeper_failures=0))


async def _waiting_lan(db: AsyncSession) -> _WaitingLan | None:
    row = (
        await db.execute(
            select(LanEvents.event_id, LanEvents.typed_address, LanEvents.location)
            .join(LanEvents.event)
            .where(LanEvents.pin_state == "waiting", lifecycle.not_over_clause())
            # Or one city Nominatim always fails on would keep the others waiting.
            .order_by(func.random())
            .limit(1)
        )
    ).one_or_none()
    return _WaitingLan(*row) if row else None


async def _claim_lookup(db: AsyncSession) -> int | None:
    """
    Takes the next lookup, for this server alone.

    ::return how many lookups in a row have failed, or None if it's too soon for another
    """

    schedule = AddressLookupSchedule
    next_try_at = func.now() + LOOKUP_INTERVAL
    failures: int | None = await db.scalar(
        insert(schedule)
        .values(sweeper_next_try_at=next_try_at)
        .on_conflict_do_update(
            index_elements=[schedule.id],
            set_={"sweeper_next_try_at": next_try_at},
            where=or_(
                schedule.sweeper_next_try_at.is_(None), schedule.sweeper_next_try_at <= func.now()
            ),
        )
        .returning(schedule.sweeper_failures)
    )
    return failures


async def _wait_longer(failures: int) -> None:
    minutes = min(FIRST_RETRY_MINUTES * 2**failures, LONGEST_RETRY_MINUTES)
    logger.warning("The address search is down. Trying a city again in %d minute(s).", minutes)
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(AddressLookupSchedule).values(
                sweeper_failures=failures + 1,
                sweeper_next_try_at=func.now() + timedelta(minutes=minutes),
            )
        )


async def _save(lan: _WaitingLan, match: AddressMatch | None, db: AsyncSession) -> None:
    """Does nothing if the LAN was cancelled, deleted or given another address meanwhile."""

    # Locked, as changing the address and cancelling lock it too.
    if not await lock_whole_events(
        and_(Events.id == lan.event_id, lifecycle.not_over_clause()), db
    ):
        return
    row = await db.get_one(LanEvents, lan.event_id)
    now = _WaitingLan(row.event_id, row.typed_address, row.location)
    if row.pin_state != "waiting" or now != lan:
        return
    if match is None:
        row.pin_state = "city_not_found"
    else:
        row.pin_state, row.lat, row.long = "city", match.latitude, match.longitude


async def run_city_pin_sweeper() -> None:
    """Background loop started in main.py's lifespan."""

    while True:
        try:
            await look_up_waiting_city()
        except Exception:
            logger.exception("Looking a waiting LAN's city up failed.")
        await asyncio.sleep(LOOKUP_INTERVAL.total_seconds())
