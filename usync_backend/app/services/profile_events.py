from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFound
from app.models.host_data import Events
from app.models.users import Profiles
from app.schemas.profile_events import ProfileEventOut, ProfileEventsOut
from app.services import event_lifecycle as lifecycle
from app.services.current_first import read_current_first
from app.services.event_identity import EventAndBracket, path_of, with_brackets
from app.services.listing_values import type_in_form
from app.services.stage_names import ListedStage, Stage

# The events a host profile runs, as its public page lists them: everyone sees the same.


async def profile_events(
    public_id: str, db: AsyncSession, *, cursor: str | None, limit: int
) -> ProfileEventsOut:
    """
    A page of the events that show this profile as their host, hosted and listed, whoever owns them:
    in current_first's order, without Cancelled Events.

    ::param public_id the profile's (404 if there is none)
    ::param cursor the previous page's, None for the first page
    """

    profile_id = await db.scalar(select(Profiles.id).where(Profiles.public_id == public_id))
    if profile_id is None:
        raise NotFound("User does not exist.")
    shown = and_(Events.host_profile_id == profile_id, ~lifecycle.cancelled_clause())
    page = await read_current_first(shown, db, cursor=cursor, limit=limit)
    targets = await with_brackets([event for event, _ in page.events], db)
    stages = await lifecycle.stages_of(targets, db)
    return ProfileEventsOut(
        events=[
            _shown(target, game, stages[target.event.id])
            for target, (_, game) in zip(targets, page.events, strict=True)
        ],
        next_cursor=page.next_cursor,
    )


def _shown(
    target: EventAndBracket, game: str | None, stage: Stage | ListedStage
) -> ProfileEventOut:
    event = target.event
    dates = lifecycle.shown_dates(event)
    return ProfileEventOut(
        id=event.id,
        bracket_public_id=target.public_id if event.hosting == "hosted" else None,
        name=target.name,
        event_type=type_in_form(event),
        game=game,
        starts_at=dates.starts_at if dates else None,
        end_date=dates.end_date if dates else None,
        timezone=dates.timezone if dates else None,
        stage=stage,
        path=path_of(event),
    )
