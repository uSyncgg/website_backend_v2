from collections.abc import Iterator
from datetime import UTC, datetime

import pytest

from tests.support.migration_events import add_bracket_event, add_host, add_listed_lan
from tests.support.migrations import MigrationDatabase, database_at

# The migration that lets bracket_events leave out what's now only on `events`. Rows the app itself
# made are in test_one_event_identity_migrations.py.

BEFORE = "a6f4c0d92e58"
AFTER = "b7d2f4a91c63"

CANCELLED_AT = datetime(2026, 9, 5, 12, tzinfo=UTC)


@pytest.fixture
def database() -> Iterator[MigrationDatabase]:
    with database_at(BEFORE) as database:
        yield database


def test_up_and_down_again_changes_nothing(database: MigrationDatabase):
    # Cancelled on its own, so its bracket isn't.
    lan_id = add_listed_lan(database, "/frag-fest", team_size=4, cancelled_at=CANCELLED_AT)
    add_bracket_event(
        database,
        "evt-staffbuilt",
        name="Frag Fest",
        event_type="lan",
        venue="Columbus, OH",
        description="Only ever on the bracket.",
        event_id=lan_id,
        listed_lan_id=lan_id,
    )
    before = database.snapshot()

    database.upgrade(AFTER)
    assert database.snapshot("bracket_events")["bracket_events"] == before["bracket_events"]
    database.downgrade(BEFORE)

    assert database.snapshot() == before


def test_the_downgrade_replaces_copies_that_went_out_of_date(database: MigrationDatabase):
    host_id, _ = add_host(database)
    lan_id = add_listed_lan(database, "/frag-fest", team_size=4, host_profile_id=host_id)
    add_bracket_event(
        database, "evt-staffbuilt", event_type="lan", event_id=lan_id, listed_lan_id=lan_id
    )
    database.upgrade(AFTER)
    database.execute(
        "UPDATE public.events SET name = 'Frag Fest 2', description = 'New.', team_size = 2,"
        " cancelled_at = %s, cancel_reason = 'admin'",
        [CANCELLED_AT],
    )

    database.downgrade(BEFORE)

    [row] = database.rows(
        "SELECT name, description, team_size, venue, host_profile_id, cancelled_at, cancel_reason"
        " FROM public.bracket_events"
    )
    assert row == {
        "name": "Frag Fest 2",
        "description": "New.",
        "team_size": 2,
        "venue": "Columbus, OH",
        "host_profile_id": host_id,
        "cancelled_at": CANCELLED_AT,
        "cancel_reason": "admin",
    }
