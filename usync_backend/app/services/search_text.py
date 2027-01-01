from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.host_data import Events
from app.schemas.listing_edits import ListingValues
from app.services import event_permissions as permissions
from app.services.listing_values import listing_values

# The text uSync staff wrote for search results names the event, its day and its place, and only
# staff can rewrite it. So once whoever runs the event changes one of those, the text goes, and
# seo_text builds one from the event as it is now.

# A league has a first day where the others have a start.
_NAMED_IN_TEXT = (
    "name",
    "game",
    "starts_at",
    "start_date",
    "end_date",
    "location",
    "address",
    "matched_address",
)


class ChangingEvent:
    """An event's listing_values around a change, for a caller that records or compares them too."""

    def __init__(self, before: ListingValues) -> None:
        self.before = before
        self._after: ListingValues | None = None

    @property
    def after(self) -> ListingValues:
        if self._after is None:
            raise RuntimeError("The event is still being changed")
        return self._after

    def finish(self, after: ListingValues) -> None:
        self._after = after


@asynccontextmanager
async def keeping_current(
    event: Events, acting: permissions.ActingOn | permissions.ActingOnWhole, db: AsyncSession
) -> AsyncIterator[ChangingEvent]:
    """
    Make every change to an event's name, game, dates or place inside this: it clears the written
    text once that's out of date. Flushes; the caller has locked the event, and commits.

    ::param event listed or hosted
    """

    changing = ChangingEvent(await listing_values(event.id, db))
    yield changing
    await db.flush()
    changing.finish(await listing_values(event.id, db))
    if permissions.only_as_staff(acting.actor, acting.action):
        return
    before, after = changing.before, changing.after
    if any(getattr(before, fact) != getattr(after, fact) for fact in _NAMED_IN_TEXT):
        event.seo_title = None
        event.seo_description = None
