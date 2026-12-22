import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from tests.support.migration_events import add_bracket_event, add_host, add_listed_lan
from tests.support.migrations import MigrationDatabase, Row, database_at

# The migration that points the brackets uSync staff built for listed LANs at the LAN's own event.

BEFORE = "e92a5c7d1f36"
AFTER = "b3d8e1f47a92"

# 10:30 AM at the venue. The LAN starts at noon the same day until it takes this start.
BRACKET_STARTS_AT = datetime(2026, 10, 30, 14, 30, tzinfo=UTC)
LAN_STARTS_AT = datetime(2026, 10, 30, 16, tzinfo=UTC)
LISTED_AT = datetime(2026, 1, 2, 3, 4, 5)
CANCELLED_AT = datetime(2026, 9, 5, 12, tzinfo=UTC)


@pytest.fixture
def database() -> Iterator[MigrationDatabase]:
    with database_at(BEFORE) as database:
        yield database


def add_lan(database: MigrationDatabase, **columns: Any) -> uuid.UUID:
    values = {"starts_at": LAN_STARTS_AT, "updated_at": LISTED_AT} | columns
    return add_listed_lan(database, f"/lan-{uuid.uuid4().hex[:8]}", **values)


def add_staff_built(
    database: MigrationDatabase,
    lan_id: uuid.UUID,
    public_id: str = "evt-staffbuilt",
    **columns: Any,
) -> uuid.UUID:
    values = {
        "name": "Frag Fest",
        "event_type": "lan",
        "venue": "Columbus, OH",
        "location_type": "in_person",
        "starts_at": BRACKET_STARTS_AT,
        "description": "",
        "registration_open": False,
    } | columns
    return add_bracket_event(database, public_id, listed_lan_id=lan_id, **values)


def add_played_group_stage(database: MigrationDatabase, event_id: uuid.UUID) -> None:
    """Hand-added entrants, with their groups played and a playoff seeded in another order."""

    entries = [uuid.uuid4() for _ in range(6)]
    for number, entry_id in enumerate(entries, start=1):
        database.insert(
            "bracket_entries",
            id=entry_id,
            event_id=event_id,
            name=f"Team {number}",
            source="hand_added",
        )
    bracket_id = uuid.uuid4()
    database.insert(
        "brackets",
        id=bracket_id,
        event_id=event_id,
        format="groups_double_elim",
        status="complete",
    )
    for seed, entry_id in enumerate(entries, start=1):
        database.insert("bracket_seeds", bracket_id=bracket_id, entry_id=entry_id, seed=seed)
    by_hand = [entries[2], entries[0], entries[5], entries[1]]
    for place, entry_id in enumerate(by_hand):
        database.insert(
            "bracket_playoff_seeds",
            bracket_id=bracket_id,
            entry_id=entry_id,
            side="winners" if place < 2 else "losers",
            seed=place % 2 + 1,
        )
    for code, stage, side_a, side_b in (
        ("g0r0m0", "group", entries[0], entries[2]),
        ("r0m0", "winners", entries[2], entries[0]),
    ):
        match_id, chat_id = uuid.uuid4(), uuid.uuid4()
        database.insert(
            "bracket_matches",
            id=match_id,
            bracket_id=bracket_id,
            code=code,
            stage=stage,
            round=0,
            slot=0,
            best_of=3,
            entry_a_id=side_a,
            entry_b_id=side_b,
            status="complete",
            score_a=2,
            score_b=1,
            winner_entry_id=side_a,
        )
        database.insert("chats", id=chat_id, kind="match")
        database.insert("match_chats", chat_id=chat_id, match_id=match_id, event_id=event_id)
        database.insert("chat_messages", chat_id=chat_id, sender_role="system", body="Good luck")
    for placement, entry_id in enumerate(entries, start=1):
        database.insert(
            "event_standings", event_id=event_id, entry_id=entry_id, placement=placement
        )


def event(database: MigrationDatabase, event_id: uuid.UUID) -> Row:
    [row] = database.rows("SELECT * FROM public.events WHERE id = %s", [event_id])
    return row


# ---- upgrade ---------------------------------------------------------------------


def test_a_staff_built_bracket_moves_to_its_lans_event_and_nothing_else_changes(
    database: MigrationDatabase,
):
    host_id, account_id = add_host(database)
    lan_id = add_lan(database)
    other_lan_id = add_lan(database)
    bracket_event_id = add_staff_built(
        database,
        lan_id,
        host_profile_id=host_id,
        format="groups_double_elim",
        group_count=2,
        group_best_of=3,
    )
    add_played_group_stage(database, bracket_event_id)
    lan, other_lan = event(database, lan_id), event(database, other_lan_id)
    before = database.snapshot()

    database.upgrade(AFTER)

    after = database.snapshot()
    assert event(database, lan_id) == lan | {
        "starts_at": BRACKET_STARTS_AT,
        "team_size": 4,
        "host_profile_id": host_id,
        "user_id": account_id,
    }
    assert event(database, other_lan_id) == other_lan
    [bracket_event] = before["bracket_events"]
    assert after["bracket_events"] == [bracket_event | {"event_id": str(lan_id)}]
    for changed in ("alembic_version", "events", "bracket_events"):
        del before[changed], after[changed]
    assert after == before


def test_a_host_who_already_owns_the_lan_stays_its_owner(database: MigrationDatabase):
    host_id, account_id = add_host(database)
    lan_id = add_lan(database, user_id=account_id)
    add_staff_built(database, lan_id, host_profile_id=host_id)

    database.upgrade(AFTER)

    assert event(database, lan_id)["user_id"] == account_id


def test_a_bracket_without_a_host_gives_its_lan_neither_a_host_nor_an_owner(
    database: MigrationDatabase,
):
    _, owner_id = add_host(database)
    unowned, owned = add_lan(database), add_lan(database, user_id=owner_id)
    add_staff_built(database, unowned, "evt-unowned000")
    add_staff_built(database, owned, "evt-owned00000")

    database.upgrade(AFTER)

    for lan_id, owner in ((unowned, None), (owned, owner_id)):
        moved = event(database, lan_id)
        assert (moved["host_profile_id"], moved["user_id"]) == (None, owner)


def test_a_cancelled_bracket_cancels_its_event_and_a_cancelled_lan_stays_so(
    database: MigrationDatabase,
):
    with_cancelled_bracket = add_lan(database)
    cancelled_itself = add_lan(database, cancelled_at=CANCELLED_AT)
    add_staff_built(
        database,
        with_cancelled_bracket,
        "evt-cancelled0",
        cancelled_at=CANCELLED_AT,
        cancel_reason="host",
    )
    add_staff_built(database, cancelled_itself, "evt-running000")

    database.upgrade(AFTER)

    for lan_id, reason in ((with_cancelled_bracket, "host"), (cancelled_itself, None)):
        moved = event(database, lan_id)
        assert (moved["cancelled_at"], moved["cancel_reason"]) == (CANCELLED_AT, reason)


def test_it_stops_on_brackets_that_dont_match_their_lan(database: MigrationDatabase):
    host_id, _ = add_host(database)
    _, other_account_id = add_host(database)
    mismatches: dict[str, dict[str, Any]] = {
        "evt-othername0": {"name": "Frag Fest 2"},
        "evt-othergame0": {"game": "Valorant"},
        "evt-othervenue": {"venue": "Cleveland, OH"},
        "evt-startslate": {"starts_at": datetime(2026, 11, 3, tzinfo=UTC)},
    }
    for public_id, columns in mismatches.items():
        add_staff_built(database, add_lan(database), public_id, **columns)
    add_staff_built(
        database,
        add_lan(database, user_id=other_account_id),
        "evt-otherowner",
        host_profile_id=host_id,
    )
    add_staff_built(database, add_lan(database), "evt-matches000", host_profile_id=host_id)
    convention = add_lan(database, game_id=None)
    add_staff_built(database, convention, "evt-convention")

    error = database.refused_upgrade(AFTER)

    for public_id in (*mismatches, "evt-otherowner", "evt-convention"):
        assert public_id in error
    assert "evt-matches000" not in error


# ---- downgrade -------------------------------------------------------------------


def test_the_downgrade_puts_everything_back(database: MigrationDatabase):
    host_id, account_id = add_host(database)
    add_staff_built(database, add_lan(database), "evt-unowned000", host_profile_id=host_id)
    claimed = add_lan(database, user_id=account_id)
    database.insert(
        "event_claims",
        id=uuid.uuid4(),
        event_id=claimed,
        account_id=account_id,
        role="organizer",
        description="I run it.",
        contact_method="email",
        contact="host@example.com",
        proof_path="proof.webp",
        status="approved",
    )
    add_staff_built(database, claimed, "evt-claimed000", host_profile_id=host_id)
    add_staff_built(
        database,
        add_lan(database),
        "evt-cancelled0",
        cancelled_at=CANCELLED_AT,
        cancel_reason="host",
    )
    add_staff_built(database, add_lan(database, cancelled_at=CANCELLED_AT), "evt-running000")
    before = database.snapshot()

    database.upgrade(AFTER)
    database.downgrade(BEFORE)

    assert database.snapshot() == before
