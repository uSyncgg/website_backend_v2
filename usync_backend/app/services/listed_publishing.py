import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Literal

from openai import AsyncOpenAI
from pydantic.alias_generators import to_snake
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import FieldProblems
from app.models.host_data import (
    Events,
    LanEvents,
    LeagueEvents,
    Region,
    TournamentEvents,
)
from app.schemas.brackets import DEFAULT_PLATFORM
from app.schemas.event_drafts import (
    DraftEventType,
    ListedDraftFields,
    ListedFactFields,
    PickedListedFields,
    SkillLevel,
)
from app.schemas.leagues import LeagueFields
from app.services import (
    event_identity,
    event_posting,
    lan_address,
    league_details,
    listed_rules,
    lookups,
)
from app.services.event_identity import NewListedFacts
from app.services.event_posting import CheckedEvent, CheckedFacts
from app.services.lan_address import LanAddress
from app.services.listed_rules import Prize

# Listed events: tournaments, LANs, conventions and leagues that are run somewhere else, live as
# soon as they're posted. Publishing a host's Draft Event as one is here, and so is what every
# listed event needs whoever posts it (check_details, new_facts, create), which staff_listings uses
# too. What each fact has to follow is in listed_rules.
#
# Each type is an entry in _TYPES: its form fields, and the check that turns them into TypeDetails.


@dataclass(frozen=True)
class TypeDetails:
    """
    What a listed event's type decides, once nothing is wrong with it.

    ::param new_row makes the row of the type's own table, from the event's id
    ::param starts_at None for a league without a start date
    """

    event_type: Literal["lan", "tournament", "league"]
    new_row: Callable[[uuid.UUID], LanEvents | TournamentEvents | LeagueEvents]
    starts_at: datetime | None
    game_id: int | None = None
    team_size: int | None = None
    end_date: date | None = None
    timezone: str | None = None


@dataclass(frozen=True)
class ListedDetails:
    """What only a listed event needs, once nothing is wrong with it."""

    external_url: str
    entry_fee_cents: int | None
    prize: Prize
    of_type: TypeDetails


@dataclass(frozen=True)
class _Place:
    address: LanAddress
    end_date: date


@dataclass(frozen=True)
class _MatchSettings:
    picked: lookups.PickedGame
    best_of: int
    regions: list[Region]
    skills: list[SkillLevel]


async def check_listed_event(
    user_id: str, form: ListedDraftFields, db: AsyncSession, *, problems: FieldProblems
) -> CheckedEvent[ListedDraftFields, ListedDetails]:
    """
    event_posting.check_new_event for a host's listed event.

    ::param form the draft's fields, without those fitting_fields() leaves out
    """

    return await event_posting.check_new_event(
        user_id,
        form,
        "post_listed_event",
        lambda: check_details(form, db),
        db,
        problems=problems,
    )


async def publish_listed_event(
    checked: CheckedEvent[ListedDraftFields, ListedDetails],
    db: AsyncSession,
    openai: AsyncOpenAI,
    *,
    event_id: uuid.UUID,
) -> Events:
    """
    Creates the listed event a host's checked form describes, unless its name is refused. The caller commits.

    ::param checked from check_listed_event, in the same transaction
    ::param event_id the new event's id
    """

    await event_posting.refuse_moderated_name(checked, openai)
    facts = replace(
        new_facts(event_id, checked.form, checked),
        user_id=checked.owner_id,
        host_profile_id=checked.host.id,
    )
    return await create(facts, checked.details, db)


async def check_details(
    form: PickedListedFields, db: AsyncSession, *, fee_bullets: list[str] | None = None
) -> ListedDetails:
    """
    What a listed event needs besides event_posting.check_facts, which takes this as its
    check_details. Refused with every problem at once.

    ::param fee_bullets as listed_rules.check_cost
    """

    problems = FieldProblems()
    with problems.gathering():
        external_url = listed_rules.external_url(form.external_url)
    with problems.gathering():
        listed_rules.check_cost(form.event_type, form.entry_fee_cents, fee_bullets)
    with problems.gathering():
        prize = listed_rules.prize(form.prize_cents, form.prize_basis)
    if form.event_type not in _TYPES:
        # check_facts says so itself, and can't pass without a type it takes.
        raise problems.refusal()
    with problems.gathering():
        of_type = await _TYPES[form.event_type].check(form, db)
    problems.raise_if_any()
    return ListedDetails(external_url, form.entry_fee_cents, prize, of_type)


def new_facts(
    event_id: uuid.UUID, form: PickedListedFields, checked: CheckedFacts[ListedDetails]
) -> NewListedFacts:
    """A checked form's facts, for create. Whoever posts it adds what only they set."""

    details, of_type = checked.details, checked.details.of_type
    return NewListedFacts(
        id=event_id,
        event_type=of_type.event_type,
        name=checked.shared.name,
        description=form.description or "",
        game_id=of_type.game_id,
        team_size=of_type.team_size,
        starts_at=of_type.starts_at,
        end_date=of_type.end_date,
        timezone=of_type.timezone,
        external_url=details.external_url,
        entry_fee_cents=details.entry_fee_cents,
        prize_cents=details.prize.cents,
        prize_basis=details.prize.basis,
    )


async def create(facts: NewListedFacts, details: ListedDetails, db: AsyncSession) -> Events:
    """Adds the listed event, at a path of its own. The caller commits."""

    event = await event_identity.add_listed_event(facts, db)
    db.add(details.of_type.new_row(facts.id))
    await db.flush()
    return event


def _place(form: PickedListedFields, starts_at: datetime | None) -> _Place:
    problems = FieldProblems()
    with problems.gathering():
        address = lan_address.address_to_publish(form)
    with problems.gathering():
        end_date = listed_rules.last_day_of_lan(form.end_date)
    problems.raise_if_any()
    listed_rules.refuse_end_before_start(end_date, address.timezone, starts_at)
    return _Place(address, end_date)


async def _match_settings(form: PickedListedFields, db: AsyncSession) -> _MatchSettings:
    problems = FieldProblems()
    with problems.gathering():
        event_posting.check_tournament_game(form.event_type, form.game)
        picked = await lookups.resolve_listed_game(form.game, form.game_title, form.game_mode, db)
    with problems.gathering():
        best_of = event_posting.odd_best_of(form.best_of)
    with problems.gathering():
        regions = listed_rules.regions(form.regions)
    with problems.gathering():
        skills = listed_rules.skills(form.skills)
    problems.raise_if_any()
    return _MatchSettings(picked, best_of, regions, skills)


async def _check_lan(form: PickedListedFields, db: AsyncSession) -> TypeDetails:
    problems = FieldProblems()
    with problems.gathering():
        team_size = event_posting.players_per_side(form.team_size)
    with problems.gathering():
        game = await lookups.game_by_key(form.game, db)
    with problems.gathering():
        in_person = _in_person(form)
    problems.raise_if_any()
    return replace(in_person, game_id=game.id, team_size=team_size)


async def _check_convention(form: PickedListedFields, db: AsyncSession) -> TypeDetails:
    return _in_person(form)


def _in_person(form: PickedListedFields) -> TypeDetails:
    place = _place(form, form.starts_at)
    return TypeDetails(
        "lan",
        place.address.new_lan,
        form.starts_at,
        end_date=place.end_date,
        timezone=place.address.timezone,
    )


async def _check_tournament(form: PickedListedFields, db: AsyncSession) -> TypeDetails:
    problems = FieldProblems()
    with problems.gathering():
        team_size = event_posting.players_per_side(form.team_size)
    with problems.gathering():
        settings = await _match_settings(form, db)
    with problems.gathering():
        listed_rules.check_optional_last_day(form.end_date, form.timezone, form.starts_at)
    problems.raise_if_any()
    picked = settings.picked

    def new_row(event_id: uuid.UUID) -> TournamentEvents:
        return TournamentEvents(
            event_id=event_id,
            best_of=settings.best_of,
            game_title_id=picked.title.id if picked.title else None,
            game_mode_id=picked.mode.id if picked.mode else None,
            regions=settings.regions,
            platform=form.platform or DEFAULT_PLATFORM,
            skills=settings.skills,
        )

    return TypeDetails(
        "tournament",
        new_row,
        form.starts_at,
        game_id=picked.game.id,
        team_size=team_size,
        end_date=form.end_date,
        timezone=form.timezone,
    )


async def _check_league(form: PickedListedFields, db: AsyncSession) -> TypeDetails:
    if not isinstance(form, LeagueFields):
        # A host's form, and check_facts says that hosts can't post one.
        raise FieldProblems().refusal()
    league = await league_details.check_league(form, db)
    return TypeDetails(
        "league",
        lambda event_id: LeagueEvents(event_id=event_id, **league.own),
        starts_at=league.starts_at,
        game_id=league.game_id,
        team_size=league.team_size,
        end_date=league.end_date,
        timezone=league.timezone,
    )


@dataclass(frozen=True)
class _ListedType:
    """
    ::param fields the form fields it has that not every type does
    ::param check what its details come from, raising InvalidFields with every problem
    """

    fields: frozenset[str]
    check: Callable[[PickedListedFields, AsyncSession], Awaitable[TypeDetails]]


_PLAYED = frozenset({"game", "teamSize"})
# `reference` is only in uSync staff's forms: a host picks a match for the draft itself.
_IN_PERSON = lan_address.FORM_KEYS | {"reference", "endDate"}
_TYPES: dict[DraftEventType | None, _ListedType] = {
    "tournament": _ListedType(
        _PLAYED
        | {"gameTitle", "gameMode", "platform", "bestOf", "regions", "skills"}
        # An online event's timezone is the one its last day is in.
        | {"endDate", "timezone"},
        _check_tournament,
    ),
    "lan": _ListedType(_PLAYED | _IN_PERSON, _check_lan),
    # A convention is a LAN with no game and no team size.
    "convention": _ListedType(_IN_PERSON, _check_convention),
    "league": _ListedType(
        _PLAYED
        | {"seasons", "startDate", "endDate", "timezone", "region", "leagueType", "leagueParent"},
        _check_league,
    ),
}
_FIELDS_OF_SOME_TYPES = frozenset[str]().union(*(each.fields for each in _TYPES.values()))


_A_TYPE: dict[DraftEventType, str] = {
    "league": "A league",
    "lan": "A LAN",
    "tournament": "A tournament",
    "convention": "A convention",
}


def unfitting_fields(event_type: object) -> frozenset[str]:
    """The form fields only other types of listed event have."""

    fitting = next((each.fields for name, each in _TYPES.items() if name == event_type), None)
    return _FIELDS_OF_SOME_TYPES - (fitting or frozenset())


def refuse_unfitting_fields(
    event_type: DraftEventType, form: ListedFactFields, problems: FieldProblems
) -> None:
    """
    A Draft Event ignores these, as its type can change. In any other form, one would only be sent
    by mistake.
    """

    sent = form.model_dump(by_alias=True, exclude_none=True)
    for field in sorted(sent.keys() & unfitting_fields(event_type)):
        words = to_snake(field).replace("_", " ")
        problems.add(field, f"{_A_TYPE[event_type]} has no {words}. Leave it out.")


def fitting_fields(form: Mapping[str, object]) -> dict[str, object]:
    """The form without the fields its type of listed event doesn't have, whatever is in them."""

    unfitting = unfitting_fields(form.get("eventType"))
    return {field: value for field, value in form.items() if field not in unfitting}
