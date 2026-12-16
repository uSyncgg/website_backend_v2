import uuid
from datetime import UTC, date, datetime
from typing import Any

from tests.support.migrations import MigrationDatabase

# Rows for migration tests that start once listed LANs are on `events` (c7a93e5d1b84 and later).

STARTS_AT = datetime(2026, 10, 30, 22, tzinfo=UTC)
CREATED_AT = datetime(2026, 9, 1, 12, tzinfo=UTC)


def add_host(database: MigrationDatabase) -> tuple[uuid.UUID, uuid.UUID]:
    """A host profile, as (its id, its account's id)."""

    profile_id, account_id = uuid.uuid4(), uuid.uuid4()
    name = profile_id.hex[:12]
    database.insert("users", id=account_id, email=f"{name}@example.com")
    database.insert(
        "profiles",
        id=profile_id,
        public_id=name,
        account_id=account_id,
        type="host",
        username=name,
        canonical_username=name,
    )
    return profile_id, account_id


def game_id(database: MigrationDatabase, name: str = "Halo") -> int:
    [game] = database.rows("SELECT id FROM public.games WHERE name = %s", [name])
    return game["id"]


def add_bracket_event(
    database: MigrationDatabase, public_id: str, *, game: str = "Halo", **columns: Any
) -> uuid.UUID:
    bracket_id = uuid.uuid4()
    values = {
        "name": "Friday Cup",
        "event_type": "tournament",
        "format": "single_elim",
        "team_size": 4,
        "best_of": 3,
        "starts_at": STARTS_AT,
        "created_at": CREATED_AT,
        "description": "Bring snacks.",
    } | columns
    database.insert(
        "bracket_events",
        id=bracket_id,
        public_id=public_id,
        game_id=game_id(database, game),
        **values,
    )
    return bracket_id


def add_listed_lan(database: MigrationDatabase, path: str, **columns: Any) -> uuid.UUID:
    """A listed LAN in Columbus, OH, from Oct 30 to Nov 1. `columns` sets other events columns."""

    event_id = uuid.uuid4()
    values = {
        "name": "Frag Fest",
        "game_id": game_id(database),
        "starts_at": STARTS_AT,
        "end_date": date(2026, 11, 1),
        "timezone": "America/New_York",
        "external_url": "https://fragfest.example.com",
    } | columns
    database.insert(
        "events",
        id=event_id,
        event_type="lan",
        hosting="listed",
        path=path,
        **values,
    )
    database.insert("lan_events", event_id=event_id, location="Columbus, OH")
    return event_id
