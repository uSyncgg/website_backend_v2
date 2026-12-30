import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Any, NamedTuple, Self

from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import Invalid

# For lists of events read a page at a time. Each page starts strictly after the last row of the one
# before, so none repeats or skips rows when events are added. What a list is sorted by, and so what
# its cursor holds, stays with the list.


class StartAndId(NamedTuple):
    """Where an event comes among others sorted by their start, then by an id."""

    starts_at: datetime
    id: uuid.UUID

    @classmethod
    def from_cursor(cls, cursor: str) -> Self:
        try:
            starts_at, id = cursor.split("|")
            position = cls(datetime.fromisoformat(starts_at), uuid.UUID(id))
        except ValueError:
            raise bad_cursor() from None
        # Postgres would read it in whatever timezone this server is in.
        if position.starts_at.tzinfo is None:
            raise bad_cursor()
        return position

    def cursor(self) -> str:
        return f"{self.starts_at.isoformat()}|{self.id}"


def bad_cursor() -> Invalid:
    return Invalid("Bad cursor.")


class Page[Row](NamedTuple):
    """
    ::param last the row the next page starts after, None if there's no next page
    """

    rows: Sequence[Row]
    last: Row | None


async def read_page[Row: tuple[Any, ...]](
    query: Select[Row], limit: int, db: AsyncSession
) -> Page[Row]:
    """
    ::param query sorted, and starting where the page does
    ::param limit how many rows a page has, at least 1
    """

    found = (await db.execute(query.limit(limit + 1))).tuples().all()
    rows = found[:limit]
    return Page(rows, rows[-1] if len(found) > limit else None)
