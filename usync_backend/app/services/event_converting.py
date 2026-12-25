import uuid
from typing import Literal, TypedDict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import AfterCommit
from app.core.errors import Conflict
from app.models.games import Games
from app.models.host_data import Events
from app.schemas.event_conversion import ConversionForm
from app.schemas.event_drafts import HostedDraftFields
from app.services import brackets
from app.services import event_permissions as permissions
from app.services.account_lock import lock_account
from app.services.event_identity import EventAndBracket, path_of
from app.services.pass_holds import has_passes

# Convert to Hosted (GLOSSARY.md): an event owner turning their listed event into a hosted one
# before it starts. Whether an event can convert at all is decided here, before looking at the form.
# What a hosted event needs is checked by the same rules as publishing one (brackets).


class ConvertedEventView(TypedDict):
    id: uuid.UUID
    hosting: Literal["hosted"]
    path: str
    bracketPublicId: str


async def convert_to_hosted(
    user_id: str, event_id: str, form: ConversionForm, db: AsyncSession, after_commit: AfterCommit
) -> ConvertedEventView:
    """
    The event's owner converts it, and registration opens. If anything is refused, the event stays
    listed as it was.
    """

    # Before the event, as deleting the account or one of its profiles does. So the host profile
    # can't be deleted meanwhile.
    await lock_account(uuid.UUID(user_id), db)
    event = (await _event_to_convert(user_id, event_id, db)).event
    bracket = await brackets.host_listed_event(
        user_id, event, await _hosted_form(form, event, db), db
    )
    converted: ConvertedEventView = {
        "id": event.id,
        "hosting": "hosted",
        "path": path_of(event),
        "bracketPublicId": bracket.public_id,
    }
    await db.commit()
    after_commit.listing_caches.clear()
    return converted


async def _event_to_convert(user_id: str, event_id: str, db: AsyncSession) -> EventAndBracket:
    """The event, row-locked, once the account may convert it and the event can be converted."""

    acting = await permissions.whole_event_for_action(user_id, event_id, "convert_event", db)
    await _require_convertible(acting.target, db)
    return acting.target


async def _require_convertible(target: EventAndBracket, db: AsyncSession) -> None:
    """Refuses (Conflict) the listed events uSync can't host, or can't convert yet."""

    event = target.event
    if event.event_type == "league":
        raise Conflict("Leagues can't be converted to hosted yet.")
    if event.event_type == "lan" and event.game_id is None:
        raise Conflict("uSync can't host a convention, so it can't be converted to hosted.")
    # Before passes, as staff only build a bracket for a LAN that has some.
    if target.bracket is not None:
        raise Conflict(
            "uSync staff built this event's bracket, so it can't be converted to hosted. "
            "Contact uSync support."
        )
    if await has_passes(event.id, db):
        raise Conflict("LANs with passes on uSync can't be converted to hosted yet.")
    # Or it would turn into a free event without its host saying so.
    if event.entry_fee_cents or event.prize_cents:
        raise Conflict("Events with an entry fee or a prize can't be converted to hosted yet.")


async def _hosted_form(form: ConversionForm, event: Events, db: AsyncSession) -> HostedDraftFields:
    """The form as publishing takes it, with what the event already settles."""

    game = (await db.scalars(select(Games.key).where(Games.id == event.game_id))).one()
    settled = {"event_type": event.event_type, "game": game}
    return HostedDraftFields.model_validate(form.model_dump(exclude_unset=True) | settled)
