import logging
import uuid
from collections.abc import Collection

from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.host_data import (
    Events,
    LeagueEvents,
    LeagueParentEvents,
    ListedEvent,
    WagerEvents,
    XpEvents,
)
from app.schemas.profile_events import OwnTableType
from app.services import event_lifecycle as lifecycle

logger = logging.getLogger(__name__)

# League parents and listed platforms, for lists that have them next to events. They aren't events:
# `events` only says who owns and hosts them, and everything else is in their own tables.


async def own_table_listings(
    events: Collection[Events], db: AsyncSession
) -> dict[uuid.UUID, ListedEvent]:
    """
    The league parents and listed platforms among these, by id. One whose own row is gone isn't there,
    so callers leave it out: a broken listing shouldn't take down a whole list.
    """

    # Only an event is listed or hosted.
    ids = {event.id for event in events if event.hosting is None}
    listings: dict[uuid.UUID, ListedEvent] = {}
    if not ids:
        return listings
    for parent in await db.scalars(
        select(LeagueParentEvents).where(LeagueParentEvents.id.in_(ids))
    ):
        listings[parent.id] = parent
    for wager in await db.scalars(select(WagerEvents).where(WagerEvents.event_id.in_(ids))):
        listings[wager.event_id] = wager
    for xp in await db.scalars(select(XpEvents).where(XpEvents.event_id.in_(ids))):
        listings[xp.event_id] = xp
    for listing_id in ids - listings.keys():
        logger.error("Listing %s has no row of its own, only the one in events", listing_id)
    return listings


def own_table_type(listing: ListedEvent) -> OwnTableType:
    if isinstance(listing, LeagueParentEvents):
        return "league_parent"
    return "wager" if isinstance(listing, WagerEvents) else "head-to-head"


def on_parents_page_clause(host_profile_id: uuid.UUID) -> ColumnElement[bool]:
    """
    Whether an event is a division that the page of its league parent lists, for a parent with this
    host. Past Events aren't on that page.
    """

    parent_event = aliased(Events)
    has_parent = (
        select(LeagueEvents.event_id)
        .join(LeagueParentEvents, LeagueParentEvents.name == LeagueEvents.group)
        .join(parent_event, parent_event.id == LeagueParentEvents.id)
        .where(LeagueEvents.event_id == Events.id, parent_event.host_profile_id == host_profile_id)
        .correlate(Events)
        .exists()
    )
    return and_(has_parent, lifecycle.in_listings_clause())
