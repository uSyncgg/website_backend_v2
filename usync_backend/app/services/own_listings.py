from collections.abc import Sequence
from datetime import UTC, datetime
from typing import NamedTuple, Self

from sqlalchemy import ColumnElement, func, literal, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.games import Games
from app.models.host_data import Events
from app.schemas.own_listings import ListedGroup, OwnListingOut, OwnListingsOut
from app.services import event_lifecycle as lifecycle
from app.services import event_permissions as permissions
from app.services.event_cancelling import can_cancel
from app.services.event_converting import can_convert
from app.services.event_deleting import can_delete_whole
from app.services.event_identity import EventAndBracket, path_of, with_brackets
from app.services.listed_editing import can_edit
from app.services.listing_values import type_in_form
from app.services.paging import StartAndId, bad_cursor, read_page
from app.services.staff_passes import EventTotals, event_totals, get_pass_counts

# The listed events an account owns, for its Event Dashboard. The ones it hosts or helps run are
# brackets.hosting_events. What each one allows is asked of the actions themselves, so the list can't
# offer what they'd refuse.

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


async def own_listings(
    user_id: str, db: AsyncSession, *, only: ListedGroup | None, cursor: str | None, limit: int
) -> OwnListingsOut:
    """
    A page of the account's listed events: current ones, then Past and Cancelled ones. In each, one
    with no dates comes first, then the latest to start.

    ::param only leave out the other group, None for both
    ::param cursor the previous page's, None for the first page
    """

    is_current = lifecycle.unfinished_clause()
    starts_at: ColumnElement[datetime] = func.coalesce(lifecycle.shown_start_clause(), _NO_START)
    query = (
        select(Events, Games.name, is_current, starts_at)
        .outerjoin(Games, Games.id == Events.game_id)
        .where(permissions.owned_event_clause(user_id), Events.hosting == "listed")
        .order_by(is_current.desc(), starts_at.desc(), Events.id.desc())
    )
    if only is not None:
        query = query.where(is_current if only == "current" else ~is_current)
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
    return OwnListingsOut(
        events=await _shown(user_id, [(event, game) for event, game, _, _ in page.rows], db),
        next_cursor=next_cursor,
    )


async def _shown(
    user_id: str, rows: Sequence[tuple[Events, str | None]], db: AsyncSession
) -> list[OwnListingOut]:
    targets = await with_brackets([event for event, _ in rows], db)
    actors = await permissions.actors_on_whole(user_id, targets, db)
    passes = await get_pass_counts([event.id for event, _ in rows], db)
    return [
        await _with_answers(
            target, game, actors[target.event.id], event_totals(passes[target.event.id]), db
        )
        for target, (_, game) in zip(targets, rows, strict=True)
    ]


async def _with_answers(
    target: EventAndBracket,
    game: str | None,
    actor: permissions.Actor,
    passes: EventTotals,
    db: AsyncSession,
) -> OwnListingOut:
    event = target.event
    dates = lifecycle.shown_dates(event)
    conversion = await can_convert(actor, target, db)
    return OwnListingOut(
        id=event.id,
        name=target.name,
        event_type=type_in_form(event),
        game=game,
        starts_at=dates.starts_at if dates else None,
        end_date=dates.end_date if dates else None,
        timezone=dates.timezone if dates else None,
        stage=lifecycle.listed_stage_of(event),
        path=path_of(event),
        paid_passes=passes["total_paid"],
        can_edit=await can_edit(actor, target, db),
        can_convert=conversion.allowed,
        cant_convert_reason=conversion.reason,
        can_cancel=await can_cancel(actor, target, db),
        can_delete=await can_delete_whole(actor, target, db),
    )
