import re
import unicodedata
from collections.abc import Iterator

from app.services.naming import new_public_id

# An event's path is its one lasting URL, made from its name when it's published.

# Already pages of their own. Postgres refuses them too (ck_events_path).
RESERVED_PATHS = frozenset({"/all", "/call-of-duty-tournaments"})
SUFFIX_LENGTH = 5


def candidate_paths(name: str, event_type: str) -> Iterator[str]:
    """
    Paths to try for a new event, best first, without end: "/friday-cup", then "/friday-cup-x7k2p"
    with a new suffix each time. A name with nothing a URL can show, such as one of only emoji,
    uses the event type: "/tournament-x7k2p".

    ::param name the event's name
    ::param event_type "league", "lan" or "tournament"
    """

    slug = _slug(name)
    if slug and f"/{slug}" not in RESERVED_PATHS:
        yield f"/{slug}"
    while True:
        yield f"/{slug or event_type}-{new_public_id(length=SUFFIX_LENGTH)}"


def _slug(name: str) -> str:
    # NFKD splits an accented letter into the letter and its accent, which isn't ASCII.
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")
