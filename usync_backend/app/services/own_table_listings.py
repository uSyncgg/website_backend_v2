import uuid
from collections.abc import Collection
from typing import NamedTuple

from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased

from app.models.host_data import (
    Events,
    EventType,
    LeagueEvents,
    LeagueParentEvents,
    ListedEvent,
    WagerEvents,
    XpEvents,
)
from app.schemas.profile_events import OwnTableType
from app.services import event_lifecycle as lifecycle

# League parents and listed platforms, for lists that have them next to events. They aren't events:
# `events` only says who owns and hosts them, and everything else is in their own tables.


class OwnTableListing(NamedTuple):
    """::param path with its leading slash"""

    name: str
    type: OwnTableType
    game: str
    path: str


_TABLES: dict[
    EventType, tuple[type[ListedEvent], InstrumentedAttribute[uuid.UUID], OwnTableType]
] = {
    "league_parent": (LeagueParentEvents, LeagueParentEvents.id, "league_parent"),
    "WAGER": (WagerEvents, WagerEvents.event_id, "wager"),
    "XP": (XpEvents, XpEvents.event_id, "head-to-head"),
}


async def own_table_listings(
    events: Collection[Events], db: AsyncSession
) -> dict[uuid.UUID, OwnTableListing]:
    """The league parents and listed platforms among these, by id."""

    listings: dict[uuid.UUID, OwnTableListing] = {}
    for event_type, (table, id_column, shown_type) in _TABLES.items():
        ids = [event.id for event in events if event.event_type == event_type]
        if not ids:
            continue
        rows = await db.execute(
            select(id_column, table.name, table.game, table.path).where(id_column.in_(ids))
        )
        for listing_id, name, game, path in rows.tuples():
            # Older league parents' paths are stored without it.
            listings[listing_id] = OwnTableListing(
                name, shown_type, game, f"/{path.removeprefix('/')}"
            )
    return listings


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
