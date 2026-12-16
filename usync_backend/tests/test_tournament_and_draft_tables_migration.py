import uuid
from collections.abc import Iterator

import pytest
from psycopg2.extras import Json

from tests.support.migrations import MigrationDatabase, database_at

# The migration that adds tournament_events and event_drafts.

BEFORE = "d41f6b8c2e07"
AFTER = "f2c9a4d7b816"


@pytest.fixture
def database() -> Iterator[MigrationDatabase]:
    with database_at(BEFORE) as database:
        yield database


def test_the_downgrade_removes_both_tables_and_keeps_the_events(database: MigrationDatabase):
    owner_id, event_id = uuid.uuid4(), uuid.uuid4()
    database.insert("users", id=owner_id, email="owner@example.com")
    database.insert(
        "events",
        id=event_id,
        event_type="tournament",
        hosting="listed",
        user_id=owner_id,
        name="Weekend Cup",
        path="/weekend-cup",
        game_id=3,
        starts_at="2026-09-04 16:00Z",
        external_url="https://weekend.example.com",
    )
    before = database.snapshot()

    database.upgrade(AFTER)
    database.insert(
        "tournament_events", event_id=event_id, best_of=3, regions=["NA"], skills=["Open"]
    )
    database.insert("event_drafts", id=uuid.uuid4(), user_id=owner_id, form=Json({}))
    database.downgrade(BEFORE)

    # Every table's rows, so a table left behind would show up too.
    assert database.snapshot() == before
