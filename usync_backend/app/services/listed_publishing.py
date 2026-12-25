import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime

from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import FieldProblems, required
from app.models.host_data import Events, LanEvents, PrizeBasis, Region, TournamentEvents
from app.schemas.brackets import DEFAULT_PLATFORM
from app.schemas.event_drafts import ListedDraftFields
from app.services import event_identity, event_posting, lookups
from app.services.event_dates import is_after_last_day

# Publishing a Draft Event as a listed event: a tournament, a LAN or a convention that's run
# somewhere else. It's live as soon as it's published.

_PLAYED = frozenset({"game", "teamSize"})
_TOURNAMENT = frozenset({"gameTitle", "gameMode", "platform", "bestOf", "regions", "skills"})
_IN_PERSON = frozenset({"location", "timezone", "endDate"})
# The fields only some types have. A convention is a LAN with no game and no team size.
_FIELDS_OF_TYPE = {
    "tournament": _PLAYED | _TOURNAMENT,
    "lan": _PLAYED | _IN_PERSON,
    "convention": _IN_PERSON,
}


def fitting_fields(form: Mapping[str, object]) -> dict[str, object]:
    """The form without the fields its type of listed event doesn't have, whatever is in them."""

    fitting = _FIELDS_OF_TYPE.get(str(form.get("eventType")), frozenset())
    unfitting = (_PLAYED | _TOURNAMENT | _IN_PERSON) - fitting
    return {field: value for field, value in form.items() if field not in unfitting}


@dataclass(frozen=True)
class _Prize:
    cents: int | None
    basis: PrizeBasis | None


@dataclass(frozen=True)
class _Place:
    location: str
    timezone: str
    end_date: date


@dataclass(frozen=True)
class _MatchSettings:
    picked: lookups.PickedGame
    best_of: int
    regions: list[Region]
    skills: list[str]


@dataclass(frozen=True)
class _ListedDetails:
    external_url: str
    entry_fee_cents: int
    prize: _Prize
    game_id: int | None
    team_size: int | None
    place: _Place | None
    match_settings: _MatchSettings | None


async def publish_listed_event(
    user_id: str,
    form: ListedDraftFields,
    db: AsyncSession,
    openai: AsyncOpenAI,
    *,
    event_id: uuid.UUID,
    problems: FieldProblems,
) -> Events:
    """
    Creates the listed event a form describes. Refused with every problem at once. The caller
    commits.

    ::param form the draft's fields, without those fitting_fields() leaves out
    ::param event_id the new event's id
    ::param problems what's already wrong with the form, reported along with the rest
    """

    checked = await event_posting.check_new_event(
        user_id,
        form,
        "post_listed_event",
        lambda: _check_details(form, db),
        db,
        openai,
        problems=problems,
    )
    event = await event_identity.add_listed_event(_facts(event_id, form, checked), db)
    _add_type_row(event_id, form, checked.details, db)
    await db.flush()
    return event


async def _check_details(form: ListedDraftFields, db: AsyncSession) -> _ListedDetails:
    problems = FieldProblems()
    with problems.gathering():
        external_url = required(
            form.external_url, "externalUrl", "Add the link to where the event is run."
        )
    with problems.gathering():
        entry_fee_cents = required(
            form.entry_fee_cents,
            "entryFeeCents",
            "Add the entry fee per player, or 0 if it's free.",
        )
    with problems.gathering():
        prize = _prize(form)

    game_id: int | None = None
    team_size: int | None = None
    place: _Place | None = None
    match_settings: _MatchSettings | None = None
    if form.event_type in ("tournament", "lan"):
        with problems.gathering():
            team_size = event_posting.players_per_side(form.team_size)
    if form.event_type == "tournament":
        with problems.gathering():
            match_settings = await _match_settings(form, db)
            game_id = match_settings.picked.game.id
    if form.event_type == "lan":
        with problems.gathering():
            game_id = (await lookups.game_by_key(form.game, db)).id
    if form.event_type in ("lan", "convention"):
        with problems.gathering():
            place = _place(form, form.starts_at)
    problems.raise_if_any()
    return _ListedDetails(
        external_url, entry_fee_cents, prize, game_id, team_size, place, match_settings
    )


def _facts(
    event_id: uuid.UUID,
    form: ListedDraftFields,
    checked: event_posting.CheckedEvent[_ListedDetails],
) -> event_identity.NewListedFacts:
    details = checked.details
    return event_identity.NewListedFacts(
        id=event_id,
        user_id=checked.owner_id,
        host_profile_id=checked.host.id,
        event_type="lan" if details.place else "tournament",
        name=checked.shared.name,
        description=form.description or "",
        game_id=details.game_id,
        team_size=details.team_size,
        starts_at=checked.shared.starts_at,
        end_date=details.place.end_date if details.place else None,
        timezone=details.place.timezone if details.place else None,
        external_url=details.external_url,
        entry_fee_cents=details.entry_fee_cents,
        prize_cents=details.prize.cents,
        prize_basis=details.prize.basis,
    )


def _add_type_row(
    event_id: uuid.UUID, form: ListedDraftFields, details: _ListedDetails, db: AsyncSession
) -> None:
    if details.place:
        # With no coordinates, the map leaves it out until addresses are looked up (#172).
        db.add(LanEvents(event_id=event_id, location=details.place.location))
    if details.match_settings:
        picked = details.match_settings.picked
        db.add(
            TournamentEvents(
                event_id=event_id,
                best_of=details.match_settings.best_of,
                game_title_id=picked.title.id if picked.title else None,
                game_mode_id=picked.mode.id if picked.mode else None,
                regions=details.match_settings.regions,
                platform=form.platform or DEFAULT_PLATFORM,
                skills=details.match_settings.skills,
            )
        )


def _prize(form: ListedDraftFields) -> _Prize:
    # A prize of 0 is no prize.
    if form.prize_cents == 0 or (form.prize_cents is None and form.prize_basis is None):
        return _Prize(None, None)
    problems = FieldProblems()
    with problems.gathering():
        cents = required(form.prize_cents, "prizeCents", "Add how much the prize pool is.")
    with problems.gathering():
        basis: PrizeBasis = required(
            form.prize_basis,
            "prizeBasis",
            "Pick whether the prize pool is guaranteed or based on entrants.",
        )
    problems.raise_if_any()
    return _Prize(cents, basis)


def _place(form: ListedDraftFields, starts_at: datetime | None) -> _Place:
    problems = FieldProblems()
    with problems.gathering():
        location = required(
            (form.location or "").strip() or None, "location", "Add where the event is held."
        )
    with problems.gathering():
        timezone = required(form.timezone, "timezone", "Pick the timezone the event is in.")
    with problems.gathering():
        end_date = required(form.end_date, "endDate", "Pick the event's last day.")
        if starts_at and form.timezone and is_after_last_day(end_date, form.timezone, starts_at):
            problems.add("endDate", "The event can't end before the day it starts.")
    problems.raise_if_any()
    return _Place(location, timezone, end_date)


async def _match_settings(form: ListedDraftFields, db: AsyncSession) -> _MatchSettings:
    problems = FieldProblems()
    with problems.gathering():
        picked = await lookups.resolve_listed_game(form.game, form.game_title, form.game_mode, db)
    with problems.gathering():
        best_of = event_posting.odd_best_of(form.best_of)
    with problems.gathering():
        regions = required(form.regions or None, "regions", "Pick at least one region.")
        if "ALL" in regions and len(regions) > 1:
            problems.add("regions", "Pick either all regions or specific ones, not both.")
    with problems.gathering():
        skills = required(form.skills or None, "skills", "Add at least one skill level.")
    problems.raise_if_any()
    return _MatchSettings(picked, best_of, regions, skills)
