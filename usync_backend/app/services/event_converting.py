import uuid
from dataclasses import dataclass
from typing import Literal, TypedDict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import AfterCommit
from app.core.errors import Conflict, DomainError, FieldProblems
from app.models.games import GameModes, Games, GameTitles
from app.models.host_data import Events, LanEvents, PrizeBasis, TournamentEvents
from app.models.users import Profiles
from app.schemas.event_conversion import ConversionForm
from app.schemas.event_drafts import HostedDraftFields
from app.schemas.form_reading import UNUSABLE_VALUE, ReadForm
from app.services import brackets, event_posting
from app.services import event_permissions as permissions
from app.services.account_lock import lock_account
from app.services.bracket_access import is_listed_lan_bracket
from app.services.claim_outcomes import send_after_commit
from app.services.claim_settling import reject_claims_on_converted
from app.services.event_identity import EventAndBracket, path_of, team_size_of
from app.services.lan_address import is_in_canada
from app.services.listed_lans import is_convention
from app.services.pass_holds import has_passes

# Convert to Hosted (GLOSSARY.md): an event owner turning their listed event into a hosted one
# before it starts. Whether an event can convert at all is decided here, before looking at the form.
# What a hosted event needs is checked by the same rules as publishing one (brackets).


class _ExplainedToOwner(Conflict):
    """
    What stops an event that could otherwise convert, and that its owner wouldn't expect to. The
    rest just can't, so its owner isn't offered it.
    """


@dataclass(frozen=True)
class ConversionAnswer:
    """
    Whether an event can convert now, before looking at the form.

    ::param reason why it can't, if its owner should be told
    """

    allowed: bool
    reason: str | None = None


class ConvertedEventView(TypedDict):
    id: uuid.UUID
    hosting: Literal["hosted"]
    path: str
    bracketPublicId: str


class ConversionStartView(TypedDict):
    hostProfile: str | None
    entryFeeCents: int | None
    teamSize: str | None
    gameTitle: str | None
    gameMode: str | None
    bestOf: int | None
    platform: str | None
    prizeCents: int | None
    prizeBasis: PrizeBasis | None


async def can_convert(
    actor: permissions.Actor, target: EventAndBracket, db: AsyncSession
) -> ConversionAnswer:
    """Whether the account could start converting the event now."""

    try:
        await permissions.require_on_whole(actor, target, "convert_event", db, lock=False)
        await _require_convertible(target, db)
    except _ExplainedToOwner as refused:
        return ConversionAnswer(allowed=False, reason=refused.message)
    except DomainError:
        return ConversionAnswer(allowed=False)
    return ConversionAnswer(allowed=True)


async def conversion_start(user_id: str, event_id: str, db: AsyncSession) -> ConversionStartView:
    """What the form starts with, from the listing. Refused as converting the event would be."""

    event = (await _event_to_convert(user_id, event_id, db, lock=False)).event
    # Only a listed tournament has match settings.
    match_settings = (
        await db.execute(
            select(TournamentEvents, GameTitles.key, GameModes.key)
            .outerjoin(GameTitles, GameTitles.id == TournamentEvents.game_title_id)
            .outerjoin(GameModes, GameModes.id == TournamentEvents.game_mode_id)
            .where(TournamentEvents.event_id == event.id)
        )
    ).first()
    listed, game_title, game_mode = match_settings or (None, None, None)
    return {
        "hostProfile": await _own_host_profile(user_id, event, db),
        "entryFeeCents": event.entry_fee_cents,
        "teamSize": team_size_of(event),
        "gameTitle": game_title,
        "gameMode": game_mode,
        "bestOf": listed.best_of if listed else None,
        "platform": listed.platform if listed else None,
        "prizeCents": event.prize_cents,
        "prizeBasis": event.prize_basis,
    }


async def _own_host_profile(user_id: str, event: Events, db: AsyncSession) -> str | None:
    """The listing's host profile, unless converting would refuse it as not one of the owner's."""

    if event.host_profile_id is None:
        return None
    profile = await db.get_one(Profiles, event.host_profile_id)
    return profile.public_id if permissions.is_own_host_profile(user_id, profile) else None


async def convert_to_hosted(
    user_id: str,
    event_id: str,
    sent: ReadForm[ConversionForm],
    db: AsyncSession,
    after_commit: AfterCommit,
) -> ConvertedEventView:
    """
    The event's owner converts it, and registration opens. If anything is refused, the event stays
    listed as it was.
    """

    # Before the event, as deleting the account or one of its profiles does. So the host profile
    # can't be deleted meanwhile.
    await lock_account(uuid.UUID(user_id), db)
    event = (await _event_to_convert(user_id, event_id, db, lock=True)).event
    # One can still wait on a listing with an owner if that owner was set by hand.
    claim_emails = await reject_claims_on_converted(event.id, db)
    problems = FieldProblems()
    form = sent.fields_reporting(problems, UNUSABLE_VALUE)
    bracket = await brackets.host_listed_event(
        user_id, event, await _hosted_form(form, event, db), db, problems=problems
    )
    converted: ConvertedEventView = {
        "id": event.id,
        "hosting": "hosted",
        "path": path_of(event),
        "bracketPublicId": bracket.public_id,
    }
    await db.commit()
    after_commit.listing_caches.clear()
    send_after_commit(claim_emails, after_commit)
    return converted


async def _event_to_convert(
    user_id: str, event_id: str, db: AsyncSession, *, lock: bool
) -> EventAndBracket:
    """The event, once the account may convert it and the event can be converted."""

    acting = await permissions.whole_event_for_action(
        user_id, event_id, "convert_event", db, lock=lock
    )
    await _require_convertible(acting.target, db)
    return acting.target


async def _require_convertible(target: EventAndBracket, db: AsyncSession) -> None:
    """Refuses (Conflict) the listed events uSync can't host, or can't convert yet."""

    event = target.event
    if event.event_type == "league":
        raise Conflict("Leagues can't be converted to hosted yet.")
    if is_convention(event):
        raise Conflict("uSync can't host a convention, so it can't be converted to hosted.")
    if event.event_type == "lan" and is_in_canada(await db.get_one(LanEvents, event.id)):
        raise Conflict(
            "uSync can't host events in Canada yet, so this one can't be converted to hosted."
        )
    if event.event_type == "tournament":
        event_posting.refuse_converting_tournament(await _game_key(event, db))
    # Before passes, as staff only build a bracket for a LAN that has some.
    if target.bracket is not None and is_listed_lan_bracket(target.bracket):
        raise _ExplainedToOwner(
            "uSync staff built this event's bracket, so it can't be converted to hosted. "
            "Contact uSync support."
        )
    if await has_passes(event.id, db):
        raise _ExplainedToOwner("LANs with passes on uSync can't be converted to hosted yet.")


async def _hosted_form(form: ConversionForm, event: Events, db: AsyncSession) -> HostedDraftFields:
    """The form as publishing takes it, with what the event already settles."""

    settled = {"event_type": event.event_type, "game": await _game_key(event, db)}
    return HostedDraftFields.model_validate(form.model_dump(exclude_unset=True) | settled)


async def _game_key(event: Events, db: AsyncSession) -> str:
    return (await db.scalars(select(Games.key).where(Games.id == event.game_id))).one()
