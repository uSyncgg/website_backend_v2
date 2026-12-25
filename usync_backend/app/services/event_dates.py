from datetime import date, datetime
from zoneinfo import ZoneInfo

from app.core.errors import Invalid
from app.models.host_data import Events

# For an event that doesn't say where it is. In UTC, an American evening would be the next day.
DEFAULT_TIMEZONE = ZoneInfo("America/New_York")


def venue_dates(starts_at: datetime, end_date: date, timezone: str) -> str:
    """
    An event's dates as text, as they are at the venue: "August 9, 2026", "September 4 - 6, 2026",
    "October 30 - November 1, 2026" or "December 31, 2026 - January 2, 2027".

    ::param starts_at when the event starts
    ::param end_date its last day at the venue
    ::param timezone the venue's timezone, such as "America/New_York"

    ::return the dates
    """

    first_day = starts_at.astimezone(ZoneInfo(timezone)).date()
    if first_day == end_date:
        return _day(end_date)
    if first_day.year != end_date.year:
        return f"{_day(first_day)} - {_day(end_date)}"
    if first_day.month != end_date.month:
        return f"{first_day:%B} {first_day.day} - {_day(end_date)}"
    return f"{first_day:%B} {first_day.day} - {end_date.day}, {end_date.year}"


def is_after_last_day(end_date: date, timezone: str, at: datetime) -> bool:
    """Whether a time is later than an event's last day at the venue."""

    # By the date at the venue, not by midnight as an instant: when the clocks change, a midnight
    # can be skipped or come twice, but every instant has one date.
    return at.astimezone(ZoneInfo(timezone)).date() > end_date


def check_starts_by_end_date(event: Events, starts_at: datetime) -> None:
    """Refuses a start after the event's last day at the venue. Hosted events have no last day."""

    if event.end_date is None or event.timezone is None:
        return
    if is_after_last_day(event.end_date, event.timezone, starts_at):
        raise Invalid(f"This event ends on {_day(event.end_date)}, so it can't start after that.")


def _day(day: date) -> str:
    return f"{day:%B} {day.day}, {day.year}"


def lan_dates(event: Events) -> str:
    """
    venue_dates for a LAN's event. Only a hosted one can have no last day or timezone: it shows the
    day it starts.
    """

    if event.starts_at is None:
        raise ValueError(f"Event {event.id} has no start, so it isn't a LAN")
    if event.hosting == "hosted" and event.end_date is None:
        return _day(event.starts_at.astimezone(DEFAULT_TIMEZONE).date())
    if event.end_date is None or event.timezone is None:
        raise ValueError(f"Event {event.id} has no last day or timezone, so it isn't a listed LAN")
    return venue_dates(event.starts_at, event.end_date, event.timezone)
