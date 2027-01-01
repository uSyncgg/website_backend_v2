import uuid
from collections.abc import Iterator

import psycopg2.errors
import pytest

from tests.support.migration_events import add_host, add_listed_lan
from tests.support.migrations import MigrationDatabase, database_at

# The migration for uSync staff reviewing Event Claims.

BEFORE = "d7f1a4c86e35"
AFTER = "a4e7c2d95b16"


@pytest.fixture
def database() -> Iterator[MigrationDatabase]:
    with database_at(BEFORE) as database:
        yield database


def add_claim(
    database: MigrationDatabase, event_id: uuid.UUID, account_id: uuid.UUID, status: str
) -> uuid.UUID:
    claim_id = uuid.uuid4()
    database.insert(
        "event_claims",
        id=claim_id,
        event_id=event_id,
        account_id=account_id,
        role="owner",
        description="I run this LAN at the same venue every year.",
        contact_method="discord",
        contact="fragfest",
        proof_path=f"{account_id}/{claim_id}.webp",
        status=status,
    )
    return claim_id


def test_claims_from_before_are_unchanged_there_and_back(database: MigrationDatabase):
    _, account_id = add_host(database)
    lan_id = add_listed_lan(database, "/frag-fest", user_id=account_id)
    for status in ("pending", "approved", "rejected"):
        add_claim(database, lan_id, account_id, status)
    before = database.snapshot()

    database.upgrade(AFTER)

    claims = database.rows("SELECT status, reason_for_host FROM public.event_claims")
    assert sorted(claim["status"] for claim in claims) == ["approved", "pending", "rejected"]
    assert [claim["reason_for_host"] for claim in claims] == [None] * 3
    assert database.rows("SELECT approved_claim_id FROM public.events") == [
        {"approved_claim_id": None}
    ]

    database.downgrade(BEFORE)
    assert database.snapshot() == before


def test_deleting_an_account_clears_the_owner_and_the_claim_they_came_from(
    database: MigrationDatabase,
):
    profile_id, account_id = add_host(database)
    lan_id = add_listed_lan(
        database, "/frag-fest", user_id=account_id, host_profile_id=profile_id
    )
    database.upgrade(AFTER)
    claim_id = add_claim(database, lan_id, account_id, "approved")
    database.execute("UPDATE public.events SET approved_claim_id = %s", [claim_id])

    database.execute("DELETE FROM public.users WHERE id = %s", [account_id])

    assert database.rows(
        "SELECT user_id, host_profile_id, approved_claim_id FROM public.events"
    ) == [{"user_id": None, "host_profile_id": None, "approved_claim_id": None}]


def test_deleting_a_claimed_event_deletes_its_claims(database: MigrationDatabase):
    _, account_id = add_host(database)
    lan_id = add_listed_lan(database, "/frag-fest", user_id=account_id)
    database.upgrade(AFTER)
    claim_id = add_claim(database, lan_id, account_id, "approved")
    database.execute("UPDATE public.events SET approved_claim_id = %s", [claim_id])

    database.execute("DELETE FROM public.lan_events")
    database.execute("DELETE FROM public.events")

    assert database.rows("SELECT id FROM public.event_claims") == []


def test_only_a_reviewed_claim_can_lose_its_proof_picture(database: MigrationDatabase):
    _, account_id = add_host(database)
    lan_id = add_listed_lan(database, "/frag-fest")
    database.upgrade(AFTER)
    add_claim(database, lan_id, account_id, "pending")

    with pytest.raises(psycopg2.errors.CheckViolation):
        database.execute("UPDATE public.event_claims SET proof_path = NULL")
    database.execute("UPDATE public.event_claims SET proof_path = NULL, status = 'revoked'")


def test_the_downgrade_keeps_undone_claims_and_those_without_a_picture(
    database: MigrationDatabase,
):
    _, account_id = add_host(database)
    lan_id = add_listed_lan(database, "/frag-fest")
    database.upgrade(AFTER)
    add_claim(database, lan_id, account_id, "revoked")
    database.execute("UPDATE public.event_claims SET proof_path = NULL")

    database.downgrade(BEFORE)

    assert database.rows("SELECT status, proof_path FROM public.event_claims") == [
        {"status": "rejected", "proof_path": ""}
    ]
