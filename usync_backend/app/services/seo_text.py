from typing import TypedDict

from app.models.host_data import Events
from app.services import event_lifecycle as lifecycle
from app.services.event_dates import event_dates
from app.services.event_identity import team_size_label

# Search results cut a longer description off, often in the middle of a word.
_DESCRIPTION_LENGTH = 155


class SeoText(TypedDict):
    seo_title: str
    seo_description: str


def seo_text(event: Events, *, game: str | None, location: str = "") -> SeoText:
    """
    What search results and shared links say of an event: the text uSync wrote for it, or else, field
    by field, text built from the rest of the event. Never store it, or it would go stale.

    ::param game the name of the event's game, None for a convention
    ::param location where the event is held, only shown for a LAN: an online event can have one too
    """

    if event.name is None:
        raise ValueError(f"Event {event.id} has no name")
    return {
        # The site adds "uSync |" itself.
        "seo_title": event.seo_title or (f"{event.name} - {game}" if game else event.name),
        "seo_description": event.seo_description or _description(event, game, location),
    }


def _description(event: Events, game: str | None, location: str) -> str:
    summary = _cut(_summary(event, game, location), _DESCRIPTION_LENGTH)
    start = _cut(
        _one_line(event.description) or _bullets(event), _DESCRIPTION_LENGTH - len(summary) - 1
    )
    return f"{summary} {start}" if start else summary


def _bullets(event: Events) -> str:
    """The detail bullets, as sentences. A hosted event's page doesn't show any it had as a listing."""

    if event.hosting != "listed":
        return ""
    bullets = [bullet for bullet in map(_one_line, event.details) if bullet]
    return " ".join(bullet if bullet[-1] in ".!?" else f"{bullet}." for bullet in bullets)


def _summary(event: Events, game: str | None, location: str) -> str:
    """Such as "4v4 Halo LAN in Columbus, OH, September 4 - 6, 2026."."""

    is_lan = event.event_type == "lan"
    if game is None:
        kind = "Convention"
    else:
        event_type = "LAN" if is_lan else event.event_type
        size = f"{team_size_label(event.team_size)} " if event.team_size else ""
        kind = f"{size}{game} {event_type}"
    place = _one_line(location).strip(" ,.") if is_lan else ""
    what_and_where = f"{kind} in {place}" if place else kind
    dates = None if lifecycle.between_seasons(event) else event_dates(event)
    return f"{what_and_where}, {dates}." if dates else f"{what_and_where}."


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _cut(text: str, length: int) -> str:
    """The text, or as many of its first words as fit, which can be none."""

    if len(text) <= length:
        return text
    whole_words = text[: max(length, 0)].rpartition(" ")[0].rstrip(" ,.;:-")
    return f"{whole_words}…" if whole_words else ""
