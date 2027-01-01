from collections.abc import Sequence
from datetime import UTC, datetime
from typing import NamedTuple, Self

from sqlalchemy import ColumnElement, func, literal, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.games import Games
from app.models.host_data import Events
from app.services import event_lifecycle as lifecycle
from app.services.paging import StartAndId, bad_cursor, read_page

# The order of a host's events, listed and hosted, wherever they're listed together: on the Event
# Dashboard (own_listings) and on a host profile (profile_events).

# Sorts an event with no dates to show before the rest of its group. Not null, which a cursor can't
# be compared with.
_NO_START = datetime(9999, 1, 1, tzinfo=UTC)


class _Position(NamedTuple):
    """Where an event comes in the list, which is sorted by these, all descending."""

    is_current: bool
    in_group: StartAndId

    @classmethod
    def from_cursor(cls, cursor: str) -> Self:
        group, _, in_group = cursor.partition("|")
        if group not in ("0", "1"):
            raise bad_cursor()
        return cls(group == "1", StartAndId.from_cursor(in_group))

    def cursor(self) -> str:
        return f"{int(self.is_current)}|{self.in_group.cursor()}"


class EventsPage(NamedTuple):
    """::param events each with the name of its game, None for a convention"""

    events: Sequence[tuple[Events, str | None]]
    next_cursor: str | None


async def read_current_first(
    condition: ColumnElement[bool], db: AsyncSession, *, cursor: str | None, limit: int
) -> EventsPage:
    """
    A page of events: current ones, then Past and Cancelled ones. In each, one with no dates comes
    first, then the latest to start.

    ::param condition which events, as a condition on Events. Not listed platforms or league parents
    ::param cursor the previous page's, None for the first page
    """

    is_current = lifecycle.unfinished_clause()
    starts_at: ColumnElement[datetime] = func.coalesce(lifecycle.shown_start_clause(), _NO_START)
    query = (
        select(Events, Games.name, is_current, starts_at)
        .outerjoin(Games, Games.id == Events.game_id)
        .where(condition)
        .order_by(is_current.desc(), starts_at.desc(), Events.id.desc())
    )
    if cursor is not None:
        after = _Position.from_cursor(cursor)
        query = query.where(
            tuple_(is_current, starts_at, Events.id)
            < tuple_(
                literal(after.is_current),
                literal(after.in_group.starts_at),
                literal(after.in_group.id),
            )
        )
    page = await read_page(query, limit, db)
    next_cursor = None
    if page.last is not None:
        last, _, last_is_current, last_starts_at = page.last
        next_cursor = _Position(last_is_current, StartAndId(last_starts_at, last.id)).cursor()
    return EventsPage([(event, game) for event, game, _, _ in page.rows], next_cursor)
