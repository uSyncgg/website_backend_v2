import uuid
from datetime import UTC, datetime
from typing import Any

from app.core.db import AsyncSessionLocal
from app.models.host_data import (
    EventFormParent,
    LeagueEvents,
    LeagueParentEvents,
    WagerEvents,
    XpEvents,
)
from tests.support.accounts import Account

# Published listings other than LANs (those are create_lan's). `fields` are what the listing's
# page shows, named as the API names them, so tests don't depend on where each one is stored.


async def create_league(
    *, owner: Account | None = None, updated_at: datetime | None = None, **fields: Any
) -> uuid.UUID:
    """A listed league, or a division if its `group` names a league parent."""

    event_id = uuid.uuid4()
    await _save(
        event_id,
        "LEAGUE",
        owner,
        LeagueEvents(event_id=event_id, **_published(updated_at), **fields),
    )
    return event_id


async def create_league_parent(
    *, owner: Account | None = None, updated_at: datetime | None = None, **fields: Any
) -> uuid.UUID:
    event_id = uuid.uuid4()
    await _save(
        event_id,
        "LEAGUE",
        owner,
        LeagueParentEvents(id=event_id, **_published(updated_at), **fields),
    )
    return event_id


async def create_wager(
    *, owner: Account | None = None, updated_at: datetime | None = None, **fields: Any
) -> uuid.UUID:
    event_id = uuid.uuid4()
    await _save(
        event_id,
        "WAGER",
        owner,
        WagerEvents(event_id=event_id, **_published(updated_at), **fields),
    )
    return event_id


async def create_head_to_head(
    *, owner: Account | None = None, updated_at: datetime | None = None, **fields: Any
) -> uuid.UUID:
    event_id = uuid.uuid4()
    await _save(
        event_id,
        "XP",
        owner,
        XpEvents(event_id=event_id, **_published(updated_at), **fields),
    )
    return event_id


def _published(updated_at: datetime | None) -> dict[str, Any]:
    return {
        "status": "approved",
        "updated_at": updated_at or datetime.now(UTC).replace(tzinfo=None),
    }


async def _save(
    event_id: uuid.UUID,
    event_type: str,
    owner: Account | None,
    listing: LeagueEvents | LeagueParentEvents | WagerEvents | XpEvents,
) -> None:
    async with AsyncSessionLocal.begin() as db:
        db.add(
            EventFormParent(id=event_id, event_type=event_type, user_id=owner.id if owner else None)
        )
        await db.flush()
        db.add(listing)
