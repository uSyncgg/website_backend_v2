import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from psycopg2.extras import Json

from tests.support.migrations import MigrationDatabase, Row, database_at

# The migration that gives every hosted event its `events` row.

BEFORE = "f2c9a4d7b816"
AFTER = "e92a5c7d1f36"

STARTS_AT = datetime(2026, 10, 30, 22, tzinfo=UTC)
CREATED_AT = datetime(2026, 9, 1, 12, tzinfo=UTC)
CANCELLED_AT = datetime(2026, 9, 5, 12, tzinfo=UTC)
PAID_OUT: dict[str, Any] = {
    "entry_fee_cents": 500,
    "prize_funding": "entry_funded",
    "host_cut_bps": 0,
    "payout_structure": Json([10_000]),
    "paid_out_at": datetime(2026, 11, 2, tzinfo=UTC),
}


@pytest.fixture
def database() -> Iterator[MigrationDatabase]:
    with database_at(BEFORE) as database:
        yield database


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


def add_listed_lan(database: MigrationDatabase, path: str) -> uuid.UUID:
    event_id = uuid.uuid4()
    database.insert(
        "events",
        id=event_id,
        event_type="lan",
        hosting="listed",
        name="Frag Fest",
        path=path,
        game_id=game_id(database),
        starts_at=STARTS_AT,
        end_date="2026-11-01",
        timezone="America/New_York",
        external_url="https://fragfest.example.com",
    )
    database.insert("lan_events", event_id=event_id, location="Columbus, OH")
    return event_id


def event_of(database: MigrationDatabase, public_id: str) -> Row:
    [row] = database.rows(
        "SELECT events.* FROM public.events JOIN public.bracket_events AS bracket"
        " ON bracket.event_id = events.id WHERE bracket.public_id = %s",
        [public_id],
    )
    return row


def path_of(database: MigrationDatabase, public_id: str) -> str:
    return event_of(database, public_id)["path"]


# ---- upgrade ---------------------------------------------------------------------


@pytest.mark.parametrize("event_type", ["league", "lan", "tournament"])
def test_a_hosted_event_gets_an_event_its_hosts_account_owns(
    database: MigrationDatabase, event_type: str
):
    host_id, account_id = add_host(database)
    add_bracket_event(
        database,
        "evt-aaaaaaaaaa",
        event_type=event_type,
        host_profile_id=host_id,
        venue="Columbus, OH",
    )
    [bracket] = database.rows("SELECT * FROM public.bracket_events")

    database.upgrade(AFTER)

    event = event_of(database, "evt-aaaaaaaaaa")
    assert event == {
        "id": event["id"],
        "user_id": account_id,
        "event_type": event_type,
        "hosting": "hosted",
        "name": "Friday Cup",
        "host_profile_id": host_id,
        "game_id": game_id(database),
        "path": "/friday-cup",
        "starts_at": STARTS_AT,
        "end_date": None,
        "timezone": None,
        "team_size": 4,
        "description": "Bring snacks.",
        "details": [],
        "external_url": None,
        "header_img": "pending",
        "banner_img": "pending",
        "seo_title": None,
        "seo_description": None,
        "verified": False,
        "archived": False,
        "cancelled_at": None,
        "cancel_reason": None,
        "entry_fee_cents": None,
        "prize_cents": None,
        "prize_basis": None,
        "fee_details": [],
        "updated_at": CREATED_AT.replace(tzinfo=None),
    }
    assert database.rows("SELECT * FROM public.bracket_events") == [
        bracket | {"event_id": event["id"]}
    ]
    assert database.rows("SELECT event_id, location, lat, long FROM public.lan_events") == (
        [{"event_id": event["id"], "location": "Columbus, OH", "lat": None, "long": None}]
        if event_type == "lan"
        else []
    )


def test_cancelled_and_paid_out_events_get_one_too(database: MigrationDatabase):
    host_id, _ = add_host(database)
    add_bracket_event(
        database,
        "evt-cancelled0",
        host_profile_id=host_id,
        cancelled_at=CANCELLED_AT,
        cancel_reason="min_entrants",
    )
    add_bracket_event(database, "evt-paidout000", host_profile_id=host_id, **PAID_OUT)

    database.upgrade(AFTER)

    cancelled = event_of(database, "evt-cancelled0")
    assert (cancelled["cancelled_at"], cancelled["cancel_reason"]) == (CANCELLED_AT, "min_entrants")
    assert cancelled["updated_at"] == CANCELLED_AT.replace(tzinfo=None)
    assert event_of(database, "evt-paidout000")["cancelled_at"] is None


def test_an_event_whose_host_profile_is_gone_has_no_owner(database: MigrationDatabase):
    add_bracket_event(database, "evt-hostless00", host_profile_id=None, **PAID_OUT)

    database.upgrade(AFTER)

    event = event_of(database, "evt-hostless00")
    assert (event["user_id"], event["host_profile_id"]) == (None, None)


def test_every_event_gets_its_own_path(database: MigrationDatabase):
    add_listed_lan(database, "/frag-fest")
    database.execute(
        "INSERT INTO public.events (id, event_type) SELECT gen_random_uuid(), 'league_parent'"
    )
    [parent] = database.rows("SELECT id FROM public.events WHERE event_type = 'league_parent'")
    database.insert(
        "league_parent_events",
        id=parent["id"],
        name="Friday Leagues",
        game="Halo",
        path="friday-cup",
        status="approved",
        banner_img="pending",
        verified=False,
    )
    later = datetime(2026, 9, 2, tzinfo=UTC)
    add_bracket_event(database, "evt-000000newer", created_at=later)
    add_bracket_event(database, "evt-000000older")
    add_bracket_event(database, "evt-00000symbol", name="🏆 !!!")
    add_bracket_event(database, "evt-0000reserve", name="Call of Duty Tournaments")
    add_bracket_event(database, "evt-000lanclash", name="Frag Fest", event_type="lan")
    add_bracket_event(database, "evt-00000parent", event_type="league")
    add_bracket_event(database, "evt-00000league", event_type="league", game="CS2")

    database.upgrade(AFTER)

    assert path_of(database, "evt-000000older") == "/friday-cup"
    assert path_of(database, "evt-000000newer") == "/friday-cup-newer"
    assert path_of(database, "evt-00000symbol") == "/tournament-ymbol"
    assert path_of(database, "evt-0000reserve") == "/call-of-duty-tournaments-serve"
    assert path_of(database, "evt-000lanclash") == "/frag-fest-clash"
    assert path_of(database, "evt-00000parent") == "/friday-cup-arent"
    assert path_of(database, "evt-00000league") == "/friday-cup"


def test_a_staff_built_bracket_is_left_alone(database: MigrationDatabase):
    lan_id = add_listed_lan(database, "/frag-fest")
    add_bracket_event(database, "evt-staffbuilt", event_type="lan", listed_lan_id=lan_id)
    before = database.snapshot("events", "lan_events")
    [bracket] = database.rows("SELECT * FROM public.bracket_events")

    database.upgrade(AFTER)

    assert database.snapshot("events", "lan_events") == before
    assert database.rows("SELECT * FROM public.bracket_events") == [bracket | {"event_id": None}]


def test_it_stops_on_a_blank_name(database: MigrationDatabase):
    add_bracket_event(database, "evt-blankname0", name=" ")
    add_bracket_event(database, "evt-aaaaaaaaaa")

    error = database.refused_upgrade(AFTER)

    assert "evt-blankname0" in error
    assert "evt-aaaaaaaaaa" not in error


# ---- downgrade -------------------------------------------------------------------


def test_the_downgrade_puts_everything_back(database: MigrationDatabase):
    host_id, _ = add_host(database)
    lan_id = add_listed_lan(database, "/frag-fest")
    add_bracket_event(database, "evt-staffbuilt", event_type="lan", listed_lan_id=lan_id)
    add_bracket_event(database, "evt-hostedlan0", event_type="lan", host_profile_id=host_id)
    add_bracket_event(database, "evt-paidout000", host_profile_id=host_id, **PAID_OUT)
    before = database.snapshot()

    database.upgrade(AFTER)
    database.downgrade(BEFORE)

    assert database.snapshot() == before


def test_the_downgrade_keeps_an_event_created_after_the_upgrade(database: MigrationDatabase):
    database.upgrade(AFTER)
    event_id = uuid.uuid4()
    database.insert(
        "events",
        id=event_id,
        event_type="lan",
        hosting="hosted",
        name="Friday Cup",
        path="/friday-cup",
        game_id=game_id(database),
        starts_at=STARTS_AT,
        team_size=4,
    )
    database.insert("lan_events", event_id=event_id, location="Columbus, OH")
    add_bracket_event(
        database, "evt-aaaaaaaaaa", event_type="lan", venue="Columbus, OH", event_id=event_id
    )
    [bracket] = database.rows("SELECT * FROM public.bracket_events")

    database.downgrade(BEFORE)

    del bracket["event_id"]
    assert database.rows("SELECT * FROM public.bracket_events") == [bracket]
    assert database.rows("SELECT id FROM public.events") == []
    assert database.rows("SELECT event_id FROM public.lan_events") == []
