import uuid
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest

from tests.support.migrations import MigrationDatabase, Row, database_at

# The migration that moves what a league shares with every event onto its `events` row, and ends
# `pending` for every other listing.

BEFORE = "d41f6b8c2e07"
AFTER = "c7a93e5d1b84"

# What every listing other than a LAN stores.
OLD_LISTING: dict[str, Any] = {
    "name": "Ladder League",
    "header_img": "https://images.example.com/header.png",
    "banner_img": "pending",
    "status": "approved",
    "verified": True,
    "game": "Halo",
    "path": "/ladder-league",
    "updated_at": datetime(2026, 1, 2, 3, 4, 5),
    "seo_title": "Ladder League | uSync",
    "seo_description": None,
}
OLD_LEAGUE: dict[str, Any] = OLD_LISTING | {
    "details": ["8 week season", "Playoffs for the top 8"],
    "fee_details": ["$40 per team"],
    "url": "https://ladder.example.com",
    "seasonality": "Fall 2026",
    "region": "NA",
    "team_size": "5v5",
    "group": None,
    "is_hs": False,
    "is_college": True,
}
OLD_PARENT: dict[str, Any] = OLD_LISTING | {"name": "Scholars League", "path": "scholars-league"}
OLD_PLATFORM: dict[str, Any] = OLD_LISTING | {
    "details": ["Matches start within 5 minutes"],
    "fee_details": [],
    "url": "https://cash.example.com",
    "restrictions": "{}",
    "availability": ["PC"],
}
# Each other listing's table: its id column, its type in `events`, and what it stores.
OTHER_LISTINGS: dict[str, tuple[str, str, dict[str, Any]]] = {
    "league_parent_events": ("id", "LEAGUE", OLD_PARENT),
    "wager_events": ("event_id", "WAGER", OLD_PLATFORM),
    "xp_events": ("event_id", "XP", OLD_PLATFORM),
}


@pytest.fixture
def database() -> Iterator[MigrationDatabase]:
    with database_at(BEFORE) as database:
        yield database


def add_league(database: MigrationDatabase, **columns: Any) -> uuid.UUID:
    event_id = uuid.uuid4()
    database.insert("events", id=event_id, event_type="LEAGUE")
    database.insert("league_events", event_id=event_id, **OLD_LEAGUE | columns)
    return event_id


def add_other(database: MigrationDatabase, table: str, **columns: Any) -> uuid.UUID:
    id_column, event_type, listing = OTHER_LISTINGS[table]
    event_id = uuid.uuid4()
    database.insert("events", id=event_id, event_type=event_type)
    database.insert(table, **{id_column: event_id} | listing | columns)
    return event_id


def event(database: MigrationDatabase, event_id: uuid.UUID) -> Row:
    [row] = database.rows("SELECT * FROM public.events WHERE id = %s", [event_id])
    return row


def league(database: MigrationDatabase, event_id: uuid.UUID) -> Row:
    [row] = database.rows("SELECT * FROM public.league_events WHERE event_id = %s", [event_id])
    return row


# ---- upgrade ---------------------------------------------------------------------


def test_a_league_moves_to_its_event_without_a_start_time(database: MigrationDatabase):
    league_id = add_league(database)
    owner_id = uuid.uuid4()
    database.insert("users", id=owner_id, email="owner@example.com")
    database.execute("UPDATE public.events SET user_id = %s", [owner_id])

    database.upgrade(AFTER)

    [halo] = database.rows("SELECT id FROM public.games WHERE name = 'Halo'")
    assert event(database, league_id) == {
        "id": league_id,
        "user_id": owner_id,
        "event_type": "league",
        "hosting": "listed",
        "name": "Ladder League",
        "host_profile_id": None,
        "game_id": halo["id"],
        "path": "/ladder-league",
        "starts_at": None,
        "end_date": None,
        "timezone": None,
        "team_size": 5,
        "description": "",
        "details": ["8 week season", "Playoffs for the top 8"],
        "external_url": "https://ladder.example.com",
        "header_img": "https://images.example.com/header.png",
        "banner_img": "pending",
        "seo_title": "Ladder League | uSync",
        "seo_description": None,
        "verified": True,
        "archived": False,
        "cancelled_at": None,
        "cancel_reason": None,
        "entry_fee_cents": None,
        "prize_cents": None,
        "prize_basis": None,
        "fee_details": ["$40 per team"],
        "updated_at": datetime(2026, 1, 2, 3, 4, 5),
    }
    # What stays, and the old copies, are untouched. The size is only on the event now.
    assert league(database, league_id) == OLD_LEAGUE | {
        "event_id": league_id,
        "drop_val": True,
        "team_size": None,
    }


@pytest.mark.parametrize(
    ("text", "team_size"),
    [
        ("1v1", 1),
        ("10v10", 10),
        ("2v2 / 3v3", None),
        ("1v1 - 5v5", None),
        ("Trios", None),
        ("4v5", None),
        ("11v11", None),
    ],
)
def test_only_one_even_team_size_becomes_a_number(
    database: MigrationDatabase, text: str, team_size: int | None
):
    league_id = add_league(database, team_size=text)

    database.upgrade(AFTER)

    assert event(database, league_id)["team_size"] == team_size
    assert league(database, league_id)["team_size"] == (None if team_size else text)


def test_leagues_of_different_games_can_share_a_path(database: MigrationDatabase):
    halo = add_league(database)
    valorant = add_league(database, game="Valorant")

    database.upgrade(AFTER)

    assert event(database, halo)["path"] == event(database, valorant)["path"] == "/ladder-league"


def test_other_listings_keep_their_facts_and_league_parents_get_their_own_type(
    database: MigrationDatabase,
):
    # A parent's game isn't checked.
    parent = add_other(database, "league_parent_events", game="Counter-Strike 2")
    add_league(database, group="Scholars League")
    wager = add_other(database, "wager_events")
    head_to_head = add_other(database, "xp_events")
    before = database.snapshot(*OTHER_LISTINGS)
    events = {event_id: event(database, event_id) for event_id in (parent, wager, head_to_head)}

    database.upgrade(AFTER)

    assert database.snapshot(*OTHER_LISTINGS) == before
    assert event(database, parent) == events[parent] | {"event_type": "league_parent"}
    assert event(database, wager) == events[wager]
    assert event(database, head_to_head) == events[head_to_head]


# ---- stops -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("columns", "reason"),
    [
        ({"status": "pending"}, "leagues that are still pending"),
        ({"game": "Chess"}, "game isn't in games"),
        ({"game": "Conventions"}, "game isn't in games"),
        ({"path": "/All"}, "path"),
        ({"path": "no-slash"}, "path"),
        ({"url": " "}, "no name or external URL"),
    ],
    ids=["pending", "unknown game", "convention", "reserved path", "no slash", "no url"],
)
def test_it_stops_and_names_a_league_it_cant_convert(
    database: MigrationDatabase, columns: dict[str, Any], reason: str
):
    good = add_league(database, path="/good")
    bad = add_league(database, **columns)

    error = database.refused_upgrade(AFTER)

    assert reason in error
    assert str(bad) in error
    assert str(good) not in error


def test_it_stops_on_every_other_pending_listing(database: MigrationDatabase):
    pending = [add_other(database, table, status="pending") for table in OTHER_LISTINGS]

    error = database.refused_upgrade(AFTER)

    assert all(str(event_id) in error for event_id in pending)


def test_it_stops_on_an_event_of_an_unknown_type(database: MigrationDatabase):
    unknown = uuid.uuid4()
    database.insert("events", id=unknown, event_type="LEAGUE")

    error = database.refused_upgrade(AFTER)

    assert "unknown type" in error
    assert str(unknown) in error


# ---- downgrade -------------------------------------------------------------------


def test_the_downgrade_puts_unchanged_listings_back_exactly(database: MigrationDatabase):
    for table in OTHER_LISTINGS:
        add_other(database, table)
    add_league(database, group="Scholars League")
    add_league(database, path="/range", team_size="2v2 / 3v3")
    # The event's own updated_at isn't restored: nothing used it before the upgrade.
    before = without_event_update_times(database)

    database.upgrade(AFTER)
    database.downgrade(BEFORE)

    assert without_event_update_times(database) == before


def without_event_update_times(database: MigrationDatabase) -> dict[str, list[Row]]:
    snapshot = database.snapshot()
    for row in snapshot["events"]:
        del row["updated_at"]
    snapshot["events"].sort(key=lambda row: row["id"])
    return snapshot


def test_the_downgrade_copies_back_what_changed_after_the_upgrade(database: MigrationDatabase):
    league_id = add_league(database)
    database.upgrade(AFTER)
    database.execute(
        "UPDATE public.events SET name = 'Ladder League 2', path = '/ladder-league-2',"
        " game_id = (SELECT id FROM public.games WHERE name = 'Valorant'), team_size = 3,"
        " external_url = 'https://new.example.com', details = '{Moved}', cancelled_at = now()"
    )
    updated_at = event(database, league_id)["updated_at"]

    database.downgrade(BEFORE)

    assert league(database, league_id) == OLD_LEAGUE | {
        "event_id": league_id,
        "drop_val": True,
        "name": "Ladder League 2",
        "path": "/ladder-league-2",
        "game": "Valorant",
        "team_size": "3v3",
        "url": "https://new.example.com",
        "details": ["Moved"],
        "updated_at": updated_at,
    }


def test_the_downgrade_fills_in_listings_added_after_the_upgrade(database: MigrationDatabase):
    renamed = add_league(database)
    database.upgrade(AFTER)
    # The new league takes the path another one had.
    database.execute("UPDATE public.events SET path = '/renamed'")
    new = uuid.uuid4()
    [halo] = database.rows("SELECT id FROM public.games WHERE name = 'Halo'")
    database.insert(
        "events",
        id=new,
        event_type="league",
        hosting="listed",
        name="New League",
        game_id=halo["id"],
        path="/ladder-league",
        external_url="https://new.example.com",
        updated_at=datetime(2026, 12, 20, 9),
    )
    database.insert(
        "league_events", event_id=new, seasonality="2027", region="EU", team_size="Trios"
    )
    parent = uuid.uuid4()
    database.insert("events", id=parent, event_type="league_parent")
    database.insert(
        "league_parent_events",
        id=parent,
        **{key: value for key, value in OLD_PARENT.items() if key != "status"},
    )

    database.downgrade(BEFORE)

    assert league(database, renamed)["path"] == "/renamed"
    assert league(database, new) == {
        "event_id": new,
        "name": "New League",
        "seasonality": "2027",
        "details": [],
        "region": "EU",
        "team_size": "Trios",
        "fee_details": [],
        "url": "https://new.example.com",
        "header_img": "pending",
        "banner_img": "pending",
        "status": "approved",
        "verified": False,
        "game": "Halo",
        "drop_val": True,
        "path": "/ladder-league",
        "group": None,
        "is_hs": False,
        "is_college": False,
        "updated_at": datetime(2026, 12, 20, 9),
        "seo_title": None,
        "seo_description": None,
    }
    [listing] = database.rows("SELECT status, updated_at FROM public.league_parent_events")
    assert listing == {"status": "approved", "updated_at": datetime(2026, 1, 2, 3, 4, 5)}
    types = database.rows("SELECT DISTINCT event_type, hosting FROM public.events")
    assert types == [{"event_type": "LEAGUE", "hosting": None}]
