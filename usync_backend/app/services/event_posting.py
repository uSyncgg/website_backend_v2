import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.errors import FieldProblems, InvalidFields, required
from app.models.users import Profiles
from app.schemas.brackets import EventCreate
from app.schemas.event_drafts import SharedDraftFields
from app.services import event_permissions as permissions
from app.services.event_limit import check_event_limit
from app.services.event_occasions import POSTING, HostingOccasion
from app.services.naming import name_refusal

# What every new event needs, whether it's hosted or listed. What only one kind needs is checked
# where that kind is published.

# A whole request, or a Draft Event's form with anything in it still missing.
NewEventForm = EventCreate | SharedDraftFields


@dataclass(frozen=True)
class _SharedFacts:
    name: str
    starts_at: datetime
    event_type: str


@dataclass(frozen=True)
class CheckedEvent[Details]:
    """A new event nothing is wrong with, ready to be created."""

    owner_id: uuid.UUID
    host: Profiles
    shared: _SharedFacts
    details: Details


async def check_new_event[Details](
    user_id: str,
    form: NewEventForm,
    action: Literal["post_listed_event", "post_hosted_event"],
    check_details: Callable[[], Awaitable[Details]],
    db: AsyncSession,
    openai: AsyncOpenAI,
    *,
    problems: FieldProblems,
) -> CheckedEvent[Details]:
    """
    Everything that has to pass before an event is posted. Refused if the account may not post it
    or has too many events, and otherwise with every problem at once. Locks the account, so create
    the event in the same transaction.

    ::param check_details checks what only this kind of event needs, raising InvalidFields
    ::param problems what's already wrong with the form, reported along with the rest
    """

    owner_id = uuid.UUID(user_id)
    with problems.gathering():
        host = await check_host(user_id, form, action, POSTING, db)
    await check_event_limit(owner_id, db)
    with problems.gathering():
        shared = _check_shared(form)
    with problems.gathering():
        details = await check_details()
    problems.raise_if_any()
    # Last, because it's a slow call to an outside service.
    refusal = await name_refusal(shared.name, openai, "event name")
    if refusal is not None:
        raise InvalidFields.one("name", refusal)
    return CheckedEvent(owner_id, host, shared, details)


async def check_host(
    user_id: str,
    form: NewEventForm,
    action: Literal["post_listed_event", "post_hosted_event"],
    occasion: HostingOccasion,
    db: AsyncSession,
) -> Profiles:
    """The profile the form shows as the event's host, refused if the account may not post as it."""

    return await permissions.require_posting_as(
        user_id, _host_profile(form.host_profile, occasion), action, occasion, db
    )


def refusal_without_hosting(form: SharedDraftFields, problems: FieldProblems) -> InvalidFields:
    """
    Why a draft that's neither hosted nor listed yet can't be published, along with everything
    else that can already be said about it.
    """

    with problems.gathering():
        _host_profile(form.host_profile, POSTING)
    with problems.gathering():
        _check_shared(form)
    problems.add("hosting", "Pick whether uSync hosts this event or only lists it.")
    return problems.refusal()


def _check_shared(form: NewEventForm) -> _SharedFacts:
    problems = FieldProblems()
    with problems.gathering():
        name = event_name(form.name)
    with problems.gathering():
        starts_at = _start_time(form.starts_at)
    with problems.gathering():
        event_type = _event_type(form.event_type)
    problems.raise_if_any()
    return _SharedFacts(name, starts_at, event_type)


def event_name(name: str | None) -> str:
    """The name without the spaces around it, refused if nothing is left."""

    name = (name or "").strip()
    if not name:
        raise InvalidFields.one("name", "Give the event a name.")
    return name


def _event_type(event_type: str | None) -> str:
    event_type = required(event_type, "eventType", "Pick what type of event this is.")
    if event_type == "league":
        raise InvalidFields.one("eventType", "Leagues can't be posted yet.")
    return event_type


def _start_time(starts_at: datetime | None) -> datetime:
    """The start time, refused if it has passed."""

    starts_at = required(starts_at, "startsAt", "Add when the event starts.")
    now = clock.now()
    if starts_at.tzinfo is None:
        # POST /brackets takes a start without a UTC offset, which is stored as this server's time.
        now = now.astimezone().replace(tzinfo=None)
    if starts_at <= now:
        raise InvalidFields.one("startsAt", "This start time has already passed. Pick a later one.")
    return starts_at


def players_per_side(team_size: str | None) -> int:
    """The 4 of a "4v4"."""

    side, other_side = required(team_size, "teamSize", "Pick a team size.").split("v")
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
