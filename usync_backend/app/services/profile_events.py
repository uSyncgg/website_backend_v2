import uuid

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFound
from app.models.host_data import Events, ListedEvent
from app.models.users import Profiles
from app.schemas.profile_events import ProfileEventOut, ProfileEventsOut
from app.services import event_lifecycle as lifecycle
from app.services.current_first import event_row, read_current_first
from app.services.event_identity import EventAndBracket, with_brackets
from app.services.event_page_paths import platform_path
from app.services.own_table_listings import (
    on_parents_page_clause,
    own_table_listings,
    own_table_type,
)
from app.services.stage_names import ListedStage, Stage

# What a host profile runs, as its public page lists it: everyone sees the same.


async def profile_events(
    public_id: str, db: AsyncSession, *, cursor: str | None, limit: int
) -> ProfileEventsOut:
    """
    A page of the events, league parents and listed platforms that show this profile as their host,
    whoever owns them: in current_first's order, without Cancelled Events. A league parent stands for
    the divisions its page lists.

    ::param public_id the profile's (404 if there is none)
    ::param cursor the previous page's, None for the first page
    """

    profile_id = await db.scalar(select(Profiles.id).where(Profiles.public_id == public_id))
    if profile_id is None:
        raise NotFound("User does not exist.")
    shown = and_(
        Events.host_profile_id == profile_id,
        ~lifecycle.cancelled_clause(),
        ~on_parents_page_clause(profile_id),
    )
    page = await read_current_first(shown, db, cursor=cursor, limit=limit)
    events = [event for event, _ in page.events]
    listings = await own_table_listings(events, db)
    targets = await with_brackets(events, db)
    stages = await lifecycle.stages_of(targets, db)
    return ProfileEventsOut(
        events=[
            _shown_listing(event.id, listings[event.id])
            if event.id in listings
            else _shown(target, game, stages[event.id])
            for target, (event, game) in zip(targets, page.events, strict=True)
            # Neither an event nor, with its own row gone, a listing that can be shown.
            if event.hosting is not None or event.id in listings
        ],
        next_cursor=page.next_cursor,
    )


def _shown(
    target: EventAndBracket, game: str | None, stage: Stage | ListedStage
) -> ProfileEventOut:
    return ProfileEventOut(
        **event_row(target, game),
        bracket_public_id=target.public_id if target.event.hosting == "hosted" else None,
        stage=stage,
    )


def _shown_listing(listing_id: uuid.UUID, listing: ListedEvent) -> ProfileEventOut:
    return ProfileEventOut(
        id=listing_id,
        bracket_public_id=None,
        name=listing.name,
        event_type=own_table_type(listing),
        game=listing.game,
        starts_at=None,
        end_date=None,
        timezone=None,
        stage=None,
        path=platform_path(listing),
    )
