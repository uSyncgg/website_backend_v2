import uuid
from datetime import UTC, datetime
from typing import NamedTuple, Self

from sqlalchemy import case, func, literal, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import Invalid
from app.models.games import Games
from app.models.host_data import Events
from app.schemas.own_listings import OwnListingOut, OwnListingsOut
from app.services import event_lifecycle as lifecycle
from app.services import event_permissions as permissions
from app.services.event_dates import event_timezone
from app.services.event_identity import EventAndBracket, path_of
from app.services.listing_values import type_in_form

# The listed events an account owns, for its Event Dashboard. The ones it hosts or helps run are
# brackets.hosting_events.

# Sorts an event with no dates to show before the rest of its group. Not null, which a cursor can't
# be compared with.
_NO_START = datetime(9999, 1, 1, tzinfo=UTC)


class _Position(NamedTuple):
    """Where an event comes in the list, which is sorted by these, all descending."""

    is_current: bool
    starts_at: datetime
    event_id: uuid.UUID

    @classmethod
    def from_cursor(cls, cursor: str) -> Self:
        try:
            is_current, starts_at, event_id = cursor.split("|")
            position = cls(
                {"1": True, "0": False}[is_current],
                datetime.fromisoformat(starts_at),
                uuid.UUID(event_id),
            )
        except (KeyError, ValueError):
            raise Invalid("Bad cursor.") from None
        if position.starts_at.tzinfo is None:
            raise Invalid("Bad cursor.")
        return position

    def cursor(self) -> str:
        return f"{int(self.is_current)}|{self.starts_at.isoformat()}|{self.event_id}"


async def own_listings(
    user_id: str, db: AsyncSession, *, cursor: str | None, limit: int
) -> OwnListingsOut:
    """
    A page of the account's listed events: current ones, then Past and Cancelled ones. In each, one
    with no dates comes first, then the latest to start.

    ::param cursor the previous page's, None for the first page
    """

    is_current = lifecycle.unfinished_clause()
    starts_at = func.coalesce(
        case((lifecycle.between_seasons_clause(), None), else_=Events.starts_at), _NO_START
    )
    query = (
        select(Events, Games.name, is_current, starts_at)
        .outerjoin(Games, Games.id == Events.game_id)
        .where(permissions.owned_event_clause(user_id), Events.hosting == "listed")
        .order_by(is_current.desc(), starts_at.desc(), Events.id.desc())
        .limit(limit + 1)
    )
    if cursor is not None:
        after = _Position.from_cursor(cursor)
        query = query.where(
            tuple_(is_current, starts_at, Events.id)
            < tuple_(literal(after.is_current), literal(after.starts_at), literal(after.event_id))
        )
    found = (await db.execute(query)).tuples().all()
    page = found[:limit]
    next_cursor = None
    if len(found) > limit:
        last, _, last_is_current, last_starts_at = page[-1]
        next_cursor = _Position(last_is_current, last_starts_at, last.id).cursor()
    return OwnListingsOut(
        events=[_shown(event, game) for event, game, _, _ in page], next_cursor=next_cursor
    )


def _shown(event: Events, game: str | None) -> OwnListingOut:
    has_dates = event.starts_at is not None and not lifecycle.between_seasons(event)
    return OwnListingOut(
        id=event.id,
        name=EventAndBracket(event, None).name,
        event_type=type_in_form(event),
        game=game,
        starts_at=event.starts_at if has_dates else None,
        end_date=event.end_date if has_dates else None,
        timezone=event_timezone(event) if has_dates else None,
        stage=lifecycle.listed_stage_of(event),
        path=path_of(event),
    )
