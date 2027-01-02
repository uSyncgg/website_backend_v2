import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.games import Games
from app.models.host_data import (
    Events,
    EventType,
    LeagueEvents,
    LeagueParentEvents,
    WagerEvents,
    XpEvents,
)
from tests.support.accounts import Account

AUTUMN_LEAGUE_PAGE = "/events/leagues/Halo/autumn-league/information"
# What only a listing's own page adds to how lists show it, here with no host or owner.
UNCLAIMED: dict[str, object] = {"host": None, "has_owner": False}

# Published listings other than LANs (those are create_lan's). `fields` are what the listing's
# page shows, named as the API names them, so tests don't depend on where each one is stored.


async def create_league(
    *, owner: Account | None = None, updated_at: datetime | None = None, **fields: Any
) -> uuid.UUID:
    """
    A listed league, or a division if its `group` names a league parent. `game` is the name of one
    of uSync's games.
    """

    event_id = uuid.uuid4()
    own_fields = {
        name: fields.pop(name)
        for name in ("seasons", "seasonality", "region", "group", "is_hs", "is_college")
        if name in fields
    }
    team_size = fields.pop("team_size")
    players, _, opponents = team_size.partition("v")
    is_one_size = players.isdecimal() and players == opponents
    async with AsyncSessionLocal.begin() as db:
        game_id = (await db.scalars(select(Games.id).where(Games.name == fields.pop("game")))).one()
        db.add(
            Events(
                id=event_id,
                event_type="league",
                hosting="listed",
                user_id=owner.id if owner else None,
                game_id=game_id,
                external_url=fields.pop("url"),
                team_size=int(players) if is_one_size else None,
                updated_at=_last_updated(updated_at),
                **fields,
            )
        )
        await db.flush()
        db.add(
            LeagueEvents(
                event_id=event_id, team_size=None if is_one_size else team_size, **own_fields
            )
        )
    return event_id


async def autumn_league(*, owner: Account | None = None, **fields: Any) -> uuid.UUID:
    """
    A listed Halo league called Autumn League, at AUTUMN_LEAGUE_PAGE.

    ::param fields as create_league, for any that differ
    """

    league = {
        "name": "Autumn League",
        "path": "/autumn-league",
        "game": "Halo",
        "url": "https://example.com",
        "team_size": "4v4",
        "seasonality": "Fall",
        "region": "NA",
    }
    return await create_league(owner=owner, **league | fields)


async def make_league_hosted(league_id: uuid.UUID) -> None:
    """Turns a listed league's rows into a hosted league's."""

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(Events)
            .where(Events.id == league_id)
            .values(
                hosting="hosted",
                starts_at=datetime(2030, 1, 1, tzinfo=UTC),
                team_size=4,
                external_url=None,
                fee_details=[],
            )
        )


async def create_league_parent(
    *,
    owner: Account | None = None,
    host: Account | None = None,
    updated_at: datetime | None = None,
    **fields: Any,
) -> uuid.UUID:
    event_id = uuid.uuid4()
    await _save(
        event_id,
        "league_parent",
        owner,
        host,
        LeagueParentEvents(id=event_id, updated_at=_last_updated(updated_at), **fields),
    )
    return event_id


# What a test that doesn't care gets.
_HALO_PLATFORM: dict[str, Any] = {"game": "Halo", "url": "https://example.com"}


async def create_wager(
    *,
    owner: Account | None = None,
    host: Account | None = None,
    updated_at: datetime | None = None,
    **fields: Any,
) -> uuid.UUID:
    event_id = uuid.uuid4()
    await _save(
        event_id,
        "WAGER",
        owner,
        host,
        WagerEvents(
            event_id=event_id, updated_at=_last_updated(updated_at), **_HALO_PLATFORM | fields
        ),
    )
    return event_id


async def create_head_to_head(
    *,
    owner: Account | None = None,
    host: Account | None = None,
    updated_at: datetime | None = None,
    **fields: Any,
) -> uuid.UUID:
    event_id = uuid.uuid4()
    await _save(
        event_id,
        "XP",
        owner,
        host,
        XpEvents(
            event_id=event_id, updated_at=_last_updated(updated_at), **_HALO_PLATFORM | fields
        ),
    )
    return event_id


def _last_updated(updated_at: datetime | None) -> datetime:
    return updated_at or clock.now().replace(tzinfo=None)


async def _save(
    event_id: uuid.UUID,
    event_type: EventType,
    owner: Account | None,
    host: Account | None,
    listing: LeagueParentEvents | WagerEvents | XpEvents,
) -> None:
    async with AsyncSessionLocal.begin() as db:
        db.add(
            Events(
                id=event_id,
                event_type=event_type,
                user_id=owner.id if owner else None,
                host_profile_id=host.profile_id if host else None,
            )
        )
        await db.flush()
        db.add(listing)
