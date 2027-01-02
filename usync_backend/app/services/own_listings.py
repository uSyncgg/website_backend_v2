from collections.abc import Sequence

from sqlalchemy import and_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.host_data import Events
from app.schemas.own_listings import ListedGroup, OwnListingOut, OwnListingsOut
from app.services import event_lifecycle as lifecycle
from app.services import event_permissions as permissions
from app.services.current_first import event_row, is_current_clause, read_current_first
from app.services.event_cancelling import can_cancel
from app.services.event_converting import can_convert
from app.services.event_deleting import can_delete_whole
from app.services.event_identity import EventAndBracket, with_brackets
from app.services.listed_brackets import can_create_listed_bracket
from app.services.listed_editing import can_edit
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
        is_current = is_current_clause()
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
    conversion = await can_convert(actor, target, db)
    return OwnListingOut(
        **event_row(target, game),
        stage=lifecycle.listed_stage_of(target.event),
        paid_passes=passes["total_paid"],
        can_edit=await can_edit(actor, target, db),
        can_convert=conversion.allowed,
        cant_convert_reason=conversion.reason,
        can_cancel=await can_cancel(actor, target, db),
        can_delete=await can_delete_whole(actor, target, db),
        bracket_id=target.bracket.public_id if target.bracket is not None else None,
        can_create_bracket=await can_create_listed_bracket(actor, target, db),
    )
