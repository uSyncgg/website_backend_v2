import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest

from tests.support.migration_events import STARTS_AT, add_bracket_event, add_host, game_id
from tests.support.migrations import MigrationDatabase, Row, database_at
from tests.support.old_listings import OLD_LAN, OLD_LEAGUE, OLD_PARENT, OLD_PLATFORM

# The migration that drops the old copies of what's now only on `events`. Rows the app itself made
# are in test_one_event_identity_migrations.py.

BEFORE = "b7d2f4a91c63"
AFTER = "c5e0a7b3d9f1"

CANCELLED_AT = datetime(2026, 9, 5, 12, tzinfo=UTC)

# What the migration drops, by table.
DROPPED = {
    "lan_events": {
        "name",
        "date",
        "details",
        "fee_details",
        "url",
        "header_img",
        "banner_img",
        "status",
        "verified",
        "archived",
        "game",
        "path",
        "updated_at",
        "seo_title",
        "seo_description",
    },
    "league_events": {
        "name",
        "details",
        "fee_details",
        "url",
        "header_img",
        "banner_img",
        "status",
        "verified",
        "game",
        "path",
        "updated_at",
        "seo_title",
        "seo_description",
    },
    "league_parent_events": {"status"},
    "wager_events": {"status"},
    "xp_events": {"status"},
    "bracket_events": {
        "name",
        "event_type",
        "host_profile_id",
        "game_id",
        "team_size",
        "starts_at",
        "description",
        "cancelled_at",
        "cancel_reason",
        "listed_lan_id",
    },
}

# The facts on `events` of the LAN in OLD_LAN, which starts at 6 PM on Oct 30 in Columbus.
LAN_EVENT: dict[str, Any] = {
    "event_type": "lan",
    "hosting": "listed",
    "name": OLD_LAN["name"],
    "path": OLD_LAN["path"],
    "starts_at": STARTS_AT,
    "end_date": date(2026, 11, 1),
    "timezone": "America/New_York",
    "details": OLD_LAN["details"],
    "fee_details": OLD_LAN["fee_details"],
    "external_url": OLD_LAN["url"],
    "header_img": OLD_LAN["header_img"],
    "banner_img": OLD_LAN["banner_img"],
    "verified": OLD_LAN["verified"],
    "archived": OLD_LAN["archived"],
    "updated_at": OLD_LAN["updated_at"],
    "seo_title": OLD_LAN["seo_title"],
}
# Its old copies, as they were when it moved, in the wording its dates have now.
LAN_COPIES = OLD_LAN | {"date": "October 30 - November 1, 2026"}


@pytest.fixture
def database() -> Iterator[MigrationDatabase]:
    with database_at(BEFORE) as database:
        yield database


def add_lan(database: MigrationDatabase, **columns: Any) -> uuid.UUID:
    """`columns` sets other events columns."""

    event_id = uuid.uuid4()
    database.insert("events", id=event_id, game_id=game_id(database), **LAN_EVENT | columns)
    database.insert("lan_events", event_id=event_id, **LAN_COPIES)
    return event_id


def add_league(database: MigrationDatabase, team_size: str) -> uuid.UUID:
    """A league whose size is a range, so it stays on league_events."""

    event_id = uuid.uuid4()
    database.insert(
        "events",
        id=event_id,
        event_type="league",
        hosting="listed",
        game_id=game_id(database),
        **{
            column: OLD_LEAGUE[column]
            for column in ("name", "path", "details", "fee_details", "header_img", "banner_img")
            + ("verified", "updated_at", "seo_title")
        },
        external_url=OLD_LEAGUE["url"],
    )
    database.insert("league_events", event_id=event_id, **OLD_LEAGUE | {"team_size": team_size})
    return event_id


def add_others(database: MigrationDatabase) -> None:
    for table, id_column, event_type, listing in (
        ("league_parent_events", "id", "league_parent", OLD_PARENT),
        ("wager_events", "event_id", "WAGER", OLD_PLATFORM),
        ("xp_events", "event_id", "XP", OLD_PLATFORM),
    ):
        event_id = uuid.uuid4()
        database.insert("events", id=event_id, event_type=event_type)
        database.insert(table, **{id_column: event_id} | listing)


def add_hosted(database: MigrationDatabase, public_id: str, **columns: Any) -> uuid.UUID:
    """A hosted tournament whose bracket still has the copies it was created with."""

    host_id, account_id = add_host(database)
    event_id = uuid.uuid4()
    facts = {
        "name": "Friday Cup",
        "event_type": "tournament",
        "host_profile_id": host_id,
        "game_id": game_id(database),
        "team_size": 4,
        "starts_at": STARTS_AT,
        "description": "Bring snacks.",
    } | columns
    database.insert(
        "events",
        id=event_id,
        user_id=account_id,
        hosting="hosted",
        path=f"/{public_id}",
        **facts,
    )
    del facts["game_id"]
    add_bracket_event(database, public_id, event_id=event_id, **facts)
    return event_id


def without_dropped(snapshot: dict[str, list[Row]]) -> dict[str, list[Row]]:
    return {
        table: sorted(
            (
                {
                    column: value
                    for column, value in row.items()
                    if column not in DROPPED.get(table, ())
                }
                for row in rows
            ),
            key=str,
        )
        for table, rows in snapshot.items()
    }


def test_up_and_down_again_changes_nothing(database: MigrationDatabase):
    lan_id = add_lan(database, team_size=4)
    add_bracket_event(
        database,
        "evt-staffbuilt",
        name=LAN_EVENT["name"],
        event_type="lan",
        venue=OLD_LAN["location"],
        description="",
        event_id=lan_id,
        listed_lan_id=lan_id,
    )
    add_league(database, "2v2 / 3v3")
    add_others(database)
    add_hosted(database, "evt-friday0000")
    add_hosted(database, "evt-cancelled0", cancelled_at=CANCELLED_AT, cancel_reason="admin")
    before = database.snapshot()

    database.upgrade(AFTER)

    after = database.snapshot()
    del before["alembic_version"], after["alembic_version"]
    # Only the old copies go: events and every other column are untouched.
    assert without_dropped(after) == without_dropped(before)
    for table, dropped in DROPPED.items():
        assert not dropped & set(after[table][0])
    database.downgrade(BEFORE)

    assert database.snapshot() == before | {"alembic_version": [{"version_num": BEFORE}]}


def test_listings_can_still_be_changed_and_added_with_what_they_have_left(
    database: MigrationDatabase,
):
    lan_id = add_lan(database)
    add_league(database, "Trios")
    database.upgrade(AFTER)

    # Their updated_at triggers went with updated_at.
    database.execute("UPDATE public.lan_events SET location = 'Toledo, OH'")
    database.execute("UPDATE public.league_events SET region = 'EU'")
    # What db-tools will write.
    event_id = uuid.uuid4()
    database.insert(
        "events",
        id=event_id,
        game_id=game_id(database),
        **LAN_EVENT | {"path": "/other-lan"},
    )
    database.insert("lan_events", event_id=event_id, location="Dayton, OH", usync_pass=False)

    rows = database.rows("SELECT event_id, location FROM public.lan_events ORDER BY location")
    assert rows == [
        {"event_id": event_id, "location": "Dayton, OH"},
        {"event_id": lan_id, "location": "Toledo, OH"},
    ]
    [league] = database.rows("SELECT region, team_size FROM public.league_events")
    assert league == {"region": "EU", "team_size": "Trios"}


def test_the_downgrade_fills_the_copies_from_events(database: MigrationDatabase):
    lan_id, league_id = add_lan(database), add_league(database, "2v2 / 3v3")
    add_others(database)
    hosted_id = add_hosted(database, "evt-friday0000")
    database.upgrade(AFTER)
    # Changed since, and a staff-built bracket made since.
    host_id, _ = add_host(database)
    database.execute("UPDATE public.events SET end_date = '2030-01-02' WHERE id = %s", [lan_id])
    database.execute(
        "UPDATE public.events SET name = 'Renamed', path = '/renamed', team_size = 2,"
        " host_profile_id = %s, starts_at = %s, cancelled_at = %s"
        " WHERE id IN (%s, %s)",
        [
            host_id,
            datetime(2030, 1, 1, 18, tzinfo=UTC),
            CANCELLED_AT,
            lan_id,
            league_id,
        ],
    )
    database.insert(
        "bracket_events",
        id=uuid.uuid4(),
        public_id="evt-staffbuilt",
        event_id=lan_id,
        format="single_elim",
        best_of=3,
    )
    database.execute(
        "UPDATE public.events SET cancelled_at = %s, cancel_reason = 'host' WHERE id = %s",
        [CANCELLED_AT, hosted_id],
    )

    updated_at = {
        row["id"]: row["updated_at"]
        for row in database.rows("SELECT id, updated_at FROM public.events")
    }

    database.downgrade(BEFORE)

    [lan] = database.rows("SELECT * FROM public.lan_events")
    assert lan == LAN_COPIES | {
        "event_id": lan_id,
        "drop_val": True,
        "name": "Renamed",
        "path": "/renamed",
        "date": "January 1 - 2, 2030",
        "updated_at": updated_at[lan_id],
    }
    [league] = database.rows("SELECT * FROM public.league_events")
    assert league == OLD_LEAGUE | {
        "event_id": league_id,
        "drop_val": True,
        "name": "Renamed",
        "path": "/renamed",
        "team_size": "2v2 / 3v3",
        "updated_at": updated_at[league_id],
    }
    for table in ("league_parent_events", "wager_events", "xp_events"):
        assert database.rows(f"SELECT status FROM public.{table}") == [{"status": "approved"}]
    copies = {
        row.pop("public_id"): row
        for row in database.rows(
            "SELECT public_id, name, event_type, host_profile_id, team_size, starts_at,"
            " description, cancelled_at, cancel_reason, listed_lan_id FROM public.bracket_events"
        )
    }
    assert copies == {
        # A LAN cancelled on its own doesn't cancel its bracket.
        "evt-staffbuilt": {
            "name": "Renamed",
            "event_type": "lan",
            "host_profile_id": host_id,
            "team_size": 2,
            "starts_at": datetime(2030, 1, 1, 18, tzinfo=UTC),
            "description": "",
            "cancelled_at": None,
            "cancel_reason": None,
            "listed_lan_id": lan_id,
        },
        "evt-friday0000": copies["evt-friday0000"]
        | {
            "name": "Friday Cup",
            "event_type": "tournament",
            "team_size": 4,
            "starts_at": STARTS_AT,
            "description": "Bring snacks.",
            "cancelled_at": CANCELLED_AT,
            "cancel_reason": "host",
            "listed_lan_id": None,
        },
    }
    assert copies["evt-friday0000"]["host_profile_id"] is not None


def test_it_stops_on_a_staff_built_brackets_description_its_event_doesnt_have(
    database: MigrationDatabase,
):
    for public_id, description in (("evt-onlyonit00", "Doors at 9."), ("evt-empty00000", "")):
        lan_id = add_lan(database)
        database.execute(
            "UPDATE public.events SET path = %s WHERE id = %s", [f"/{public_id}", lan_id]
        )
        database.execute(
            "UPDATE public.lan_events SET path = %s WHERE event_id = %s", [f"/{public_id}", lan_id]
        )
        add_bracket_event(
            database,
            public_id,
            event_type="lan",
            description=description,
            event_id=lan_id,
            listed_lan_id=lan_id,
        )

    error = database.refused_upgrade(AFTER)

    assert "evt-onlyonit00" in error
    assert "evt-empty00000" not in error
