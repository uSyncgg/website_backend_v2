from datetime import datetime

from app.core import clock
from app.core.errors import FieldProblems, InvalidFields, required
from app.schemas.event_drafts import SharedDraftFields

# What every new event needs, whether it's hosted or listed. What only one kind needs is checked
# where that kind is published.


def event_name(name: str | None) -> str:
    """The name without the spaces around it, refused if nothing is left."""

    name = (name or "").strip()
    if not name:
        raise InvalidFields.one("name", "Give the event a name.")
    return name


def start_time(starts_at: datetime | None) -> datetime:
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


def event_type[Type: str](event_type: Type | None) -> Type:
    return required(event_type, "eventType", "Pick what type of event this is.")


def host_profile(public_id: str | None) -> str:
    """The public id of the profile shown as the host. Whether it may be is up to permissions."""

    return required(public_id, "hostProfile", "Pick a host profile to post this event from.")


def check_shared(form: SharedDraftFields, problems: FieldProblems) -> None:
    """Everything that can be said about a draft whose kind isn't known yet."""

    with problems.gathering():
        event_name(form.name)
    with problems.gathering():
        start_time(form.starts_at)
    with problems.gathering():
        event_type(form.event_type)
    with problems.gathering():
        host_profile(form.host_profile)
