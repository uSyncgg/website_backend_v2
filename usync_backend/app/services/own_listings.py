from collections.abc import Sequence

from sqlalchemy import and_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.host_data import Events
from app.schemas.own_listings import ListedGroup, OwnListingOut, OwnListingsOut
from app.services import event_lifecycle as lifecycle
from app.services import event_permissions as permissions
from app.services.current_first import read_current_first
from app.services.event_cancelling import can_cancel
from app.services.event_converting import can_convert
from app.services.event_deleting import can_delete_whole
from app.services.event_identity import EventAndBracket, path_of, with_brackets
from app.services.listed_editing import can_edit
from app.services.listing_values import type_in_form
from app.services.staff_passes import EventTotals, event_totals, get_pass_counts

# The listed events an account owns, for its Event Dashboard. The ones it hosts or helps run are
# brackets.hosting_events. What each one allows is asked of the actions themselves, so the list can't
# offer what they'd refuse.


async def own_listings(
    user_id: str, db: AsyncSession, *, only: ListedGroup | None, cursor: str | None, limit: int
) -> OwnListingsOut:
    """
    A page of the account's listed events, in current_first's order.

    ::param only leave out the other group, None for both
    ::param cursor the previous page's, None for the first page
    """

    condition = and_(permissions.owned_event_clause(user_id), Events.hosting == "listed")
    if only is not None:
        is_current = lifecycle.unfinished_clause()
        condition = and_(condition, is_current if only == "current" else ~is_current)
    page = await read_current_first(condition, db, cursor=cursor, limit=limit)
    return OwnListingsOut(
        events=await _shown(user_id, page.events, db), next_cursor=page.next_cursor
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
