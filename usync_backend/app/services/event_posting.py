import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.errors import Conflict, FieldProblems, InvalidFields, required
from app.models.users import Profiles
from app.schemas.brackets import ONE_TEAM_SIZE, EventCreate
from app.schemas.event_drafts import SharedDraftFields, SharedEventFields
from app.services import event_permissions as permissions
from app.services.event_limit import check_event_limit
from app.services.event_occasions import POSTING, HostingOccasion
from app.services.naming import name_refusal

# What every new event needs, whether it's hosted or listed. What only one kind needs is checked
# where that kind is published.

# A whole request, or a form with anything in it still missing.
NewEventForm = EventCreate | SharedEventFields
# One that also says which host profile the event is posted from.
HostsForm = EventCreate | SharedDraftFields


@dataclass(frozen=True)
class PostingRules:
    """
    What every new event has to follow that depends on who posts it.

    ::param types the types of event they may post
    ::param can_have_started whether it may already be underway
    """

    types: frozenset[str]
    can_have_started: bool


POSTED_BY_HOSTS = PostingRules(
    frozenset({"tournament", "lan", "convention"}), can_have_started=False
)
POSTED_BY_STAFF = PostingRules(
    frozenset({"tournament", "lan", "convention", "league"}), can_have_started=True
)

_PLURALS: dict[str, str] = {
    "league": "Leagues",
    "lan": "LANs",
    "tournament": "Tournaments",
    "convention": "Conventions",
}


@dataclass(frozen=True)
class _SharedFacts:
    """
    ::param _starts_at None for a league, whose days are checked with its details. Only hosted events
        read it, and none is a league: a listed one's start is in its details
    """

    name: str
    _starts_at: datetime | None
    event_type: str

    @property
    def starts_at(self) -> datetime:
        if self._starts_at is None:
            raise ValueError(f'The start of the league "{self.name}" is in its details')
        return self._starts_at


@dataclass(frozen=True)
class CheckedFacts[Details]:
    """A new event's facts, once nothing is wrong with them."""

    shared: _SharedFacts
    details: Details


@dataclass(frozen=True)
class CheckedEvent[Form: HostsForm, Details](CheckedFacts[Details]):
    """A host's new event nothing is wrong with, ready to be created."""

    form: Form
    owner_id: uuid.UUID
    host: Profiles


async def check_facts[Details](
    form: NewEventForm,
    check_details: Callable[[], Awaitable[Details]],
    rules: PostingRules,
) -> CheckedFacts[Details]:
    """
    What's checked of every new event, whoever posts it. Refused with every problem at once.

    ::param check_details checks what only this kind of event needs, raising InvalidFields
    ::param rules POSTED_BY_HOSTS or POSTED_BY_STAFF
    """

    problems = FieldProblems()
    with problems.gathering():
        shared = _check_shared(form, rules)
    with problems.gathering():
        details = await check_details()
    problems.raise_if_any()
    return CheckedFacts(shared, details)


async def check_new_event[Form: HostsForm, Details](
    user_id: str,
    form: Form,
    action: Literal["post_listed_event", "post_hosted_event"],
    check_details: Callable[[], Awaitable[Details]],
    db: AsyncSession,
    *,
    problems: FieldProblems,
) -> CheckedEvent[Form, Details]:
    """
    Everything that has to pass before a host's event is posted, except refuse_moderated_name.
    Refused if the account may not post it or has too many events, and otherwise with every problem
    at once. To create the event, lock the account first and create it in the same transaction, as
    check_event_limit says.

    ::param check_details as check_facts
    ::param problems what's already wrong with the form, reported along with the rest. AllProblems
        also keeps why the account may not post it, instead of stopping there
    """

    owner_id = uuid.UUID(user_id)
    with problems.gathering():
        host = await check_host(user_id, form, action, POSTING, db)
    with problems.gathering():
        await check_event_limit(owner_id, db)
    with problems.gathering():
        facts = await check_facts(form, check_details, POSTED_BY_HOSTS)
    problems.raise_if_any()
    return CheckedEvent(facts.shared, facts.details, form, owner_id, host)


async def refuse_moderated_name[Form: HostsForm, Details](
    checked: CheckedEvent[Form, Details], openai: AsyncOpenAI
) -> None:
    """
    The last check before a host's event is created. Apart from check_new_event because it's a slow,
    paid call to an outside service, so it's only for an event that's really being posted.
    """

    refusal = await name_refusal(checked.shared.name, openai, "event name")
    if refusal is not None:
        raise InvalidFields.one("name", refusal)


async def check_host(
    user_id: str,
    form: HostsForm,
    action: Literal["post_listed_event", "post_hosted_event"],
    occasion: HostingOccasion,
    db: AsyncSession,
) -> Profiles:
    """The profile the form shows as the event's host, refused if the account may not post as it."""

    return await permissions.require_posting_as(
        user_id, _host_profile(form.host_profile, occasion), action, occasion, db
    )


def refusal_without_hosting(form: SharedDraftFields, problems: FieldProblems) -> Exception:
    """
    Why a draft that's neither hosted nor listed yet can't be published, along with everything
    else that can already be said about it.
    """

    with problems.gathering():
        _host_profile(form.host_profile, POSTING)
    with problems.gathering():
        _check_shared(form, POSTED_BY_HOSTS)
    problems.add("hosting", "Pick whether uSync hosts this event or only lists it.")
    return problems.refusal()


def _check_shared(form: NewEventForm, rules: PostingRules) -> _SharedFacts:
    problems = FieldProblems()
    with problems.gathering():
        name = event_name(form.name)
    starts_at = None
    if form.event_type != "league" or "league" not in rules.types:
        with problems.gathering():
            starts_at = required_start(form.starts_at)
            if not rules.can_have_started:
                refuse_past_start(starts_at)
    with problems.gathering():
        event_type = _event_type(form.event_type, rules)
    problems.raise_if_any()
    return _SharedFacts(name, starts_at, event_type)


def event_name(name: str | None) -> str:
    """The name without the spaces around it, refused if nothing is left."""

    name = (name or "").strip()
    if not name:
        raise InvalidFields.one("name", "Give the event a name.")
    return name


def _event_type(event_type: str | None, rules: PostingRules) -> str:
    event_type = required(event_type, "eventType", "Pick what type of event this is.")
    if event_type not in rules.types:
        raise InvalidFields.one("eventType", f"{_PLURALS[event_type]} can't be posted yet.")
    return event_type


def _has_tournaments(game: str) -> bool:
    """Whether uSync has a tournaments section for the game."""

    return game == "call_of_duty"


def check_tournament_game(event_type: str | None, game: str | None) -> None:
    """Refuses a tournament for a game uSync has no tournaments section for."""

    if event_type == "tournament" and game is not None and not _has_tournaments(game):
        raise InvalidFields.one("game", "Only Call of Duty tournaments can be posted for now.")


def refuse_converting_tournament(game: str) -> None:
    """
    check_tournament_game, for a listed tournament that would convert to hosted. Older ones can be
    for another game, which the form has no way to change.
    """

    if not _has_tournaments(game):
        raise Conflict(
            "uSync can only host Call of Duty tournaments for now, so this one can't be converted "
            "to hosted."
        )


def require_entry_fee(event_type: str | None, entry_fee_cents: int | None) -> None:
    """Refuses an event that doesn't say what it costs, or it would be posted as free by accident."""

    if entry_fee_cents is None:
        # Not everyone at a convention plays.
        cost = "price per person" if event_type == "convention" else "entry fee per player"
        raise InvalidFields.one("entryFeeCents", f"Add the {cost}, or 0 if it's free.")


def required_start(starts_at: datetime | None) -> datetime:
    return required(starts_at, "startsAt", "Add when the event starts.")


def refuse_past_start(starts_at: datetime) -> None:
    now = clock.now()
    if starts_at.tzinfo is None:
        # POST /brackets takes a start without a UTC offset, which is stored as this server's time.
        now = now.astimezone().replace(tzinfo=None)
    if starts_at <= now:
        raise InvalidFields.one("startsAt", "This start time has already passed. Pick a later one.")


def players_per_side(team_size: str | None) -> int:
    """The 4 of a "4v4"."""

    team_size = required(team_size, "teamSize", "Pick a team size.")
    if not ONE_TEAM_SIZE.fullmatch(team_size):
        # Only uSync staff's form takes these, for leagues.
        raise InvalidFields.one("teamSize", "Give one team size, such as 4v4.")
    side, other_side = team_size.split("v")
    if side != other_side:
        raise InvalidFields.one("teamSize", "Both sides need the same team size.")
    return int(side)


def odd_best_of(best_of: int | None) -> int:
    best_of = required(best_of, "bestOf", "Pick a best of.")
    if best_of % 2 == 0:
        raise InvalidFields.one("bestOf", "Best of has to be odd.")
    return best_of


def _host_profile(public_id: str | None, occasion: HostingOccasion) -> str:
    """The public id of the profile shown as the host. Whether it may be is up to permissions."""

    return required(public_id, "hostProfile", occasion.host_profile_missing)
