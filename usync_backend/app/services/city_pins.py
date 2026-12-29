import asyncio
import logging

from sqlalchemy import and_

from app.core.db import AsyncSessionLocal
from app.core.dependencies import ListingCaches
from app.models.host_data import Events
from app.services import address_lookup, lan_address
from app.services import event_lifecycle as lifecycle
from app.services.address_lookup import AddressSearchDown
from app.services.event_identity import lock_whole_events

logger = logging.getLogger(__name__)

# Pins for LANs published with a city entered by hand (lan_address): each waits here until its city
# is looked up. A pin goes on the city, or there's none if the city is unknown.
#
# This is a background job of its own, not part of the bracket sweeper, so a slow lookup can't hold
# up refunds and payouts. Nor does it use an advisory lock: that would mean keeping a transaction
# open during the lookup. The servers take turns in address_lookup instead.


async def look_up_waiting_city(listing_caches: ListingCaches) -> None:
    """
    One run of the job: looks up the city of one waiting LAN, unless another server just did or the
    address search is down and it's too soon to try again.

    ::param listing_caches this server's own. Any other's show the pin once theirs expire
    """

    async with AsyncSessionLocal() as db:
        waiting = await lan_address.waiting_city(lifecycle.not_over_clause(), db)
    if waiting is None:
        return
    try:
        match = await address_lookup.find_city(waiting.city, waiting.state)
    except AddressSearchDown:
        return
    async with AsyncSessionLocal.begin() as db:
        # Locked, as changing the address and cancelling lock it too.
        still_on = await lock_whole_events(
            and_(Events.id == waiting.event_id, lifecycle.not_over_clause()), db
        )
        has_new_pin = bool(still_on) and await lan_address.settle_city(waiting, match, db)
    if has_new_pin:
        listing_caches.clear()


async def run_city_pin_sweeper(listing_caches: ListingCaches) -> None:
    """Background loop started in main.py's lifespan."""

    while True:
        try:
            await look_up_waiting_city(listing_caches)
        except Exception:
            logger.exception("Looking a waiting LAN's city up failed.")
        await asyncio.sleep(address_lookup.CITY_INTERVAL.total_seconds())
