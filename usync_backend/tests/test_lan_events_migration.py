import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest

from tests.support.migrations import MigrationDatabase, Row, database_at

# The migration that moves what a listed LAN shares with every event onto its `events` row.

BEFORE = "b81c4e2f9d63"
AFTER = "d41f6b8c2e07"
DATES_FILE = f"{AFTER}_lan_dates.csv"

OLD_LAN: dict[str, Any] = {
    "name": "Frag Fest",
    "date": "Oct 30th - Nov 1st, 2026",
    "location": "Columbus, OH",
    "details": ["Double elimination", "Bring your own controller"],
    "fee_details": ["$120 per team"],
    "url": "https://fragfest.example.com",
    "header_img": "https://images.example.com/header.png",
    "banner_img": "pending",
    "status": "approved",
    "verified": True,
    "archived": True,
    "game": "Halo",
    "path": "/frag-fest",
    "lat": 39.96,
    "long": -82.99,
    "updated_at": datetime(2026, 1, 2, 3, 4, 5),
    "seo_title": "Frag Fest | uSync",
    "seo_description": None,
    "usync_pass": True,
}


@pytest.fixture
def database() -> Iterator[MigrationDatabase]:
    with database_at(BEFORE) as database:
        yield database


def add_lan(database: MigrationDatabase, **columns: Any) -> uuid.UUID:
    event_id = uuid.uuid4()
    database.insert("events", id=event_id, event_type="LAN")
    database.insert("lan_events", event_id=event_id, **OLD_LAN | columns)
    return event_id


def review_dates(database: MigrationDatabase, *reviewed: str) -> None:
    """Each is "event_id,name,start_date,end_date,timezone,cancelled"."""

    header = "event_id,name,start_date,end_date,timezone,cancelled"
    database.replace_data_file(DATES_FILE, "\n".join([header, *reviewed]) + "\n")


def event(database: MigrationDatabase, event_id: uuid.UUID) -> Row:
    [row] = database.rows("SELECT * FROM public.events WHERE id = %s", [event_id])
    return row


def lan(database: MigrationDatabase, event_id: uuid.UUID) -> Row:
    [row] = database.rows("SELECT * FROM public.lan_events WHERE event_id = %s", [event_id])
    return row


def add_owner(database: MigrationDatabase) -> uuid.UUID:
    owner_id = uuid.uuid4()
    database.insert("users", id=owner_id, email="owner@example.com")
    return owner_id


# ---- upgrade ---------------------------------------------------------------------


def test_a_listed_lan_moves_to_its_event_with_the_reviewed_dates(database: MigrationDatabase):
    lan_id = add_lan(database)
    owner_id = add_owner(database)
    database.execute("UPDATE public.events SET user_id = %s", [owner_id])
    review_dates(database, f"{lan_id},Frag Fest,2026-10-30,2026-11-01,America/New_York,")

    database.upgrade(AFTER)

    [halo] = database.rows("SELECT id FROM public.games WHERE name = 'Halo'")
    assert event(database, lan_id) == {
        "id": lan_id,
        "user_id": owner_id,
        "event_type": "lan",
        "hosting": "listed",
        "name": "Frag Fest",
        "host_profile_id": None,
        "game_id": halo["id"],
        "path": "/frag-fest",
        # Noon in Columbus, which is still on summer time.
        "starts_at": datetime(2026, 10, 30, 16, tzinfo=UTC),
        "end_date": date(2026, 11, 1),
        "timezone": "America/New_York",
        "team_size": None,
        "description": "",
        "details": ["Double elimination", "Bring your own controller"],
        "external_url": "https://fragfest.example.com",
        "header_img": "https://images.example.com/header.png",
        "banner_img": "pending",
        "seo_title": "Frag Fest | uSync",
        "seo_description": None,
        "verified": True,
        "archived": True,
        "cancelled_at": None,
        "cancel_reason": None,
        "entry_fee_cents": None,
        "prize_cents": None,
        "prize_basis": None,
        "fee_details": ["$120 per team"],
        "updated_at": datetime(2026, 1, 2, 3, 4, 5),
    }
    # What stays, and the old copies, are untouched.
    assert lan(database, lan_id) == OLD_LAN | {"event_id": lan_id, "drop_val": True}


def test_a_convention_has_no_game(database: MigrationDatabase):
    lan_id = add_lan(database, game="Conventions")
    review_dates(database, f"{lan_id},Frag Fest,2026-10-30,2026-11-01,America/New_York,")

    database.upgrade(AFTER)

    assert event(database, lan_id)["game_id"] is None


def test_only_lans_marked_in_the_reviewed_list_are_cancelled(database: MigrationDatabase):
    cancelled = add_lan(database)
    going_ahead = add_lan(database, path="/other")
    review_dates(
        database,
        f"{cancelled},Frag Fest,2026-10-30,2026-11-01,America/New_York,yes",
        f"{going_ahead},Frag Fest,2026-10-30,2026-11-01,America/New_York,",
    )
    [before] = database.rows("SELECT now()")

    database.upgrade(AFTER)

    assert event(database, cancelled)["cancelled_at"] >= before["now"]
    assert event(database, cancelled)["cancel_reason"] is None
    assert event(database, going_ahead)["cancelled_at"] is None


def test_reviewed_dates_of_a_lan_that_isnt_there_are_ignored(database: MigrationDatabase):
    review_dates(database, f"{uuid.uuid4()},Gone,2026-10-30,2026-11-01,America/New_York,")

    database.upgrade(AFTER)

    assert database.rows("SELECT * FROM public.events") == []


def test_other_listings_and_staff_built_brackets_are_untouched(database: MigrationDatabase):
    lan_id = add_lan(database)
    review_dates(database, f"{lan_id},Frag Fest,2026-10-30,2026-11-01,America/New_York,")
    league_id = uuid.uuid4()
    database.insert("events", id=league_id, event_type="LEAGUE")
    database.insert(
        "league_events",
        event_id=league_id,
        **{
            key: value
            for key, value in OLD_LAN.items()
            if key not in ("date", "location", "archived", "lat", "long", "usync_pass")
        },
        seasonality="Fall 2026",
        region="NA",
        team_size="4v4",
    )
    database.execute(
        "INSERT INTO public.bracket_events (id, public_id, name, event_type, format, team_size,"
        " best_of, starts_at, game_id, listed_lan_id)"
        " SELECT gen_random_uuid(), 'evt-1', 'Frag Fest', 'lan', 'single_elim', 4, 3,"
        " '2026-10-30 14:30Z', id, %s FROM public.games WHERE name = 'Halo'",
        [lan_id],
    )
    before = database.snapshot("league_events", "bracket_events")

    database.upgrade(AFTER)

    assert database.snapshot("league_events", "bracket_events") == before
    assert event(database, league_id)["event_type"] == "LEAGUE"
    assert event(database, league_id)["hosting"] is None


# ---- stops -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("columns", "reason"),
    [
        ({"status": "pending"}, "still pending"),
        ({"game": "Chess"}, "game isn't in games"),
        ({"path": "/All"}, "path"),
        ({"path": "no-slash"}, "path"),
        ({"url": " "}, "no name or external URL"),
    ],
    ids=["pending", "unknown game", "reserved path", "path without a slash", "no url"],
)
def test_it_stops_and_names_a_lan_it_cant_convert(
    database: MigrationDatabase, columns: dict[str, Any], reason: str
):
    good = add_lan(database, path="/good")
    bad = add_lan(database, **columns)
    review_dates(
        database,
        f"{good},Frag Fest,2026-10-30,2026-11-01,America/New_York,",
        f"{bad},Frag Fest,2026-10-30,2026-11-01,America/New_York,",
    )

    error = database.refused_upgrade(AFTER)

    assert reason in error
    assert str(bad) in error
    assert str(good) not in error


def test_it_stops_if_a_lan_isnt_in_the_reviewed_list(database: MigrationDatabase):
    reviewed = add_lan(database)
    missing = [add_lan(database, path="/one"), add_lan(database, path="/two")]
    review_dates(database, f"{reviewed},Frag Fest,2026-10-30,2026-11-01,America/New_York,")

    error = database.refused_upgrade(AFTER)

    assert "missing from" in error
    assert all(str(event_id) in error for event_id in missing)
    assert str(reviewed) not in error


def test_it_stops_on_an_event_with_nothing_behind_it(database: MigrationDatabase):
    orphan = uuid.uuid4()
    database.insert("events", id=orphan, event_type="LEAGUE")

    error = database.refused_upgrade(AFTER)

    assert "no listing" in error
    assert str(orphan) in error


@pytest.mark.parametrize(
    "reviewed",
    [
        "2026-11-02,2026-11-01,America/New_York,",
        "2026-10-30,2026-11-01,America/Columbus,",
        "2026-10-30,2026-11-01,America/New_York,maybe",
        "Oct 30,2026-11-01,America/New_York,",
    ],
    ids=["ends before it starts", "unknown timezone", "unclear cancelled", "not a date"],
)
def test_it_stops_on_a_mistake_in_the_reviewed_list(database: MigrationDatabase, reviewed: str):
    lan_id = add_lan(database)
    review_dates(database, f"{lan_id},Frag Fest,{reviewed}")

    assert str(lan_id) in database.refused_upgrade(AFTER)


def test_it_stops_if_a_lan_is_in_the_reviewed_list_twice(database: MigrationDatabase):
    lan_id = add_lan(database)
    line = f"{lan_id},Frag Fest,2026-10-30,2026-11-01,America/New_York,"
    review_dates(database, line, line)

    assert str(lan_id) in database.refused_upgrade(AFTER)


# ---- downgrade -------------------------------------------------------------------


def test_the_downgrade_puts_an_unchanged_lan_back_exactly(database: MigrationDatabase):
    lan_id = add_lan(database)
    convention = add_lan(database, path="/con", game="Conventions", lat=0.0, long=0.0)
    review_dates(
        database,
        f"{lan_id},Frag Fest,2026-10-30,2026-11-01,America/New_York,",
        f"{convention},Frag Fest,2026-10-30,2026-11-01,America/New_York,yes",
    )
    before = database.snapshot()

    database.upgrade(AFTER)
    database.downgrade(BEFORE)

    assert database.snapshot() == before


def test_the_downgrade_copies_back_what_changed_after_the_upgrade(database: MigrationDatabase):
    lan_id = add_lan(database)
    review_dates(database, f"{lan_id},Frag Fest,2026-10-30,2026-11-01,America/New_York,")
    database.upgrade(AFTER)
    database.execute(
        "UPDATE public.events SET name = 'Frag Fest 2', game_id = NULL, path = '/frag-fest-2',"
        " starts_at = '2026-12-31 17:00Z', end_date = '2027-01-02', archived = false,"
        " external_url = 'https://new.example.com', details = '{Moved}'"
    )
    updated_at = event(database, lan_id)["updated_at"]

    database.downgrade(BEFORE)

    assert lan(database, lan_id) == OLD_LAN | {
        "event_id": lan_id,
        "drop_val": True,
        "name": "Frag Fest 2",
        "game": "Conventions",
        "path": "/frag-fest-2",
        "date": "Dec 31, 2026 - Jan 2, 2027",
        "archived": False,
        "url": "https://new.example.com",
        "details": ["Moved"],
        "updated_at": updated_at,
    }


def test_the_downgrade_gives_a_path_back_to_the_lan_that_has_it_now(database: MigrationDatabase):
    first, second = add_lan(database, path="/first"), add_lan(database, path="/second")
    review_dates(
        database,
        f"{first},Frag Fest,2026-10-30,2026-11-01,America/New_York,",
        f"{second},Frag Fest,2026-10-30,2026-11-01,America/New_York,",
    )
    database.upgrade(AFTER)
    for lan_id, path in ((first, "/swapping"), (second, "/first"), (first, "/second")):
        database.execute("UPDATE public.events SET path = %s WHERE id = %s", [path, lan_id])

    database.downgrade(BEFORE)

    assert (lan(database, first)["path"], lan(database, second)["path"]) == ("/second", "/first")


@pytest.mark.parametrize(
    ("start", "end", "shown"),
    [
        ("2027-08-09", "2027-08-09", "Aug 9, 2027"),
        ("2027-09-04", "2027-09-06", "Sep 4 - 6, 2027"),
        ("2027-10-30", "2027-11-01", "Oct 30 - Nov 1, 2027"),
    ],
)
def test_the_downgrade_fills_in_a_lan_listed_after_the_upgrade(
    database: MigrationDatabase, start: str, end: str, shown: str
):
    database.upgrade(AFTER)
    event_id = uuid.uuid4()
    database.insert(
        "events",
        id=event_id,
        event_type="lan",
        hosting="listed",
        name="New LAN",
        path="/new-lan",
        # 8 PM in Honolulu is already the next day in UTC.
        starts_at=datetime.fromisoformat(f"{start}T20:00:00-10:00"),
        end_date=end,
        timezone="Pacific/Honolulu",
        external_url="https://new.example.com",
    )
    database.insert("lan_events", event_id=event_id, location="Honolulu, HI")

    database.downgrade(BEFORE)

    assert database.rows("SELECT id, event_type FROM public.events") == [
        {"id": event_id, "event_type": "LAN"}
    ]
    restored = lan(database, event_id)
    assert restored.pop("updated_at") is not None
    assert restored == {
        "event_id": event_id,
        "name": "New LAN",
        "date": shown,
        "location": "Honolulu, HI",
        "details": [],
        "fee_details": [],
        "url": "https://new.example.com",
        "header_img": "pending",
        "banner_img": "pending",
        "status": "approved",
        "verified": False,
        "archived": False,
        "game": "Conventions",
        "drop_val": True,
        "path": "/new-lan",
        "lat": 0.0,
        "long": 0.0,
        "seo_title": None,
        "seo_description": None,
        "usync_pass": False,
    }
