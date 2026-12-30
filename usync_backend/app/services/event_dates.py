from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

from app.core.errors import Invalid
from app.models.host_data import Events

# For an event that doesn't say where it is. In UTC, an American evening would be the next day.
DEFAULT_TIMEZONE = "America/New_York"


def event_timezone(event: Events) -> str:
    return event.timezone or DEFAULT_TIMEZONE


def first_day(event: Events) -> date | None:
    """The day an event starts, where it is. None if it has no start."""

    if event.starts_at is None:
        return None
    return local_day(event.starts_at, event_timezone(event))


def local_day(at: datetime, timezone: str) -> date:
    return at.astimezone(ZoneInfo(timezone)).date()


def start_of_day(day: date, timezone: str) -> datetime:
    """When a day starts there: midnight, or just after it on a day whose midnight is skipped."""

    return datetime.combine(day, time(), ZoneInfo(timezone))


def same_local_time(at: datetime, timezone: str, new_timezone: str) -> datetime:
    """
    When it's the same date and time of day in another timezone. If the clocks change then, a time
    that's skipped there becomes the same time after the change, and one that comes twice is the
    first.

    ::param timezone where `at` is read as a local time
    """

    local = at.astimezone(ZoneInfo(timezone))
    # In UTC, as Python never finds a time the clocks skip or repeat equal to one elsewhere.
    return local.replace(tzinfo=ZoneInfo(new_timezone)).astimezone(UTC)


def venue_dates(starts_at: datetime, end_date: date, timezone: str) -> str:
    """
    An event's dates as text, as they are at the venue: "August 9, 2026", "September 4 - 6, 2026",
    "October 30 - November 1, 2026" or "December 31, 2026 - January 2, 2027".

    ::param starts_at when the event starts
    ::param end_date its last day at the venue
    ::param timezone the venue's timezone, such as "America/New_York"

    ::return the dates
    """

    start_date = starts_at.astimezone(ZoneInfo(timezone)).date()
    if start_date == end_date:
        return _day(end_date)
    if start_date.year != end_date.year:
        return f"{_day(start_date)} - {_day(end_date)}"
    if start_date.month != end_date.month:
        return f"{start_date:%B} {start_date.day} - {_day(end_date)}"
    return f"{start_date:%B} {start_date.day} - {end_date.day}, {end_date.year}"


def is_after_last_day(end_date: date, timezone: str, at: datetime) -> bool:
    """Whether a time is later than an event's last day at the venue."""

    # By the date at the venue, not by midnight as an instant: when the clocks change, a midnight
    # can be skipped or come twice, but every instant has one date.
    return at.astimezone(ZoneInfo(timezone)).date() > end_date


def check_starts_by_end_date(event: Events, starts_at: datetime) -> None:
    """Refuses a start after the event's last day at the venue, if it has one."""

    if event.end_date is None or event.timezone is None:
        return
    if is_after_last_day(event.end_date, event.timezone, starts_at):
        raise Invalid(f"This event ends on {_day(event.end_date)}, so it can't start after that.")


def _day(day: date) -> str:
    return f"{day:%B} {day.day}, {day.year}"


def event_dates(event: Events) -> str | None:
    """
    venue_dates for any event. One with no last day shows the day it starts, and one with no start
    has no dates.
    """

    start_date = first_day(event)
    if event.starts_at is None or start_date is None:
        return None
    if event.end_date is None or event.timezone is None:
        return _day(start_date)
    return venue_dates(event.starts_at, event.end_date, event.timezone)


def lan_dates(event: Events) -> str:
    """
    event_dates for a LAN's event. Only one posted as hosted can have no last day or timezone.
    """

    dates = event_dates(event)
    if dates is None:
        raise ValueError(f"Event {event.id} has no start, so it isn't a LAN")
    if event.hosting != "hosted" and (event.end_date is None or event.timezone is None):
        raise ValueError(f"Event {event.id} has no last day or timezone, so it isn't a listed LAN")
    return dates
