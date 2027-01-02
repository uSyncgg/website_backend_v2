import os
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime

import httpx
import pytest

from tests.support.accounts import create_staff
from tests.support.claim_review import to_undo, undo
from tests.support.local_database import BACKEND_DIR, connect
from tests.support.migration_events import add_host, add_listed_lan, game_id
from tests.support.migrations import MigrationDatabase, Row, database_at
from tests.support.old_listings import OLD_PARENT, OLD_PLATFORM
from tests.support.responses import json_object

# scripts/record_hand_approved_claims.py, run as Matt runs it, on rows from before the migration for
# reviewing Event Claims.

BEFORE = "d7f1a4c86e35"
SCRIPT = BACKEND_DIR / "scripts" / "record_hand_approved_claims.py"


@pytest.fixture
def database() -> Iterator[MigrationDatabase]:
    with database_at(BEFORE) as database:
        yield database


def add_lan(database: MigrationDatabase, name: str, **columns: object) -> uuid.UUID:
    return add_listed_lan(database, f"/{name.lower().replace(' ', '-')}", name=name, **columns)


def add_league(
    database: MigrationDatabase, name: str, *, group: str | None = None, **columns: object
) -> uuid.UUID:
    event_id = uuid.uuid4()
    database.insert(
        "events",
        id=event_id,
        event_type="league",
        hosting="listed",
        name=name,
        path=f"/{name.lower().replace(' ', '-')}",
        game_id=game_id(database),
        external_url="https://ladder.example.com",
        **columns,
    )
    database.insert("league_events", event_id=event_id, region="NA", group=group)
    return event_id


def add_other(
    database: MigrationDatabase,
    table: str,
    *,
    owner: uuid.UUID | None = None,
    host_profile_id: uuid.UUID | None = None,
    **columns: object,
) -> uuid.UUID:
    """A League Parent, wager or head-to-head, by its table."""

    id_column, event_type, listing = {
        "league_parent_events": ("id", "league_parent", OLD_PARENT),
        "wager_events": ("event_id", "WAGER", OLD_PLATFORM),
        "xp_events": ("event_id", "XP", OLD_PLATFORM),
    }[table]
    event_id = uuid.uuid4()
    database.insert(
        "events", id=event_id, event_type=event_type, user_id=owner, host_profile_id=host_profile_id
    )
    values = {name: value for name, value in listing.items() if name != "status"} | columns
    database.insert(table, **{id_column: event_id} | values)
    return event_id


def add_claim(
    database: MigrationDatabase,
    event_id: uuid.UUID,
    account_id: uuid.UUID,
    status: str = "pending",
    **columns: object,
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
        **columns,
    )
    return claim_id


def verify(database: MigrationDatabase, account_id: uuid.UUID) -> None:
    database.execute("UPDATE public.users SET verified = true WHERE id = %s", [account_id])


def came_from(database: MigrationDatabase, event_id: uuid.UUID) -> tuple[object, object, object]:
    """The listing's owner, host and approved claim."""

    [event] = database.rows(
        "SELECT user_id, host_profile_id, approved_claim_id FROM public.events WHERE id = %s",
        [event_id],
    )
    return event["user_id"], event["host_profile_id"], event["approved_claim_id"]


def claim_row(database: MigrationDatabase, claim_id: uuid.UUID) -> Row:
    [claim] = database.rows("SELECT * FROM public.event_claims WHERE id = %s", [claim_id])
    return claim


def start(*arguments: str) -> subprocess.Popen[str]:
    # The tests' settings are in os.environ, so it can only reach this run's own database.
    return subprocess.Popen(
        [sys.executable, str(SCRIPT), *arguments],
        cwd=BACKEND_DIR,
        env=os.environ,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def run_script(*arguments: str) -> str:
    """What it printed."""

    process = start(*arguments)
    printed, errors = process.communicate(timeout=60)
    assert process.returncode == 0, errors
    return printed


def wait_until_blocked(database: MigrationDatabase) -> None:
    """Returns once the script waits for a row someone else has locked."""

    deadline = time.monotonic() + 30
    while not database.rows(
        "SELECT 1 FROM pg_stat_activity"
        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
    ):
        assert time.monotonic() < deadline, "The script never got to the locked row"
        time.sleep(0.02)


def section(printed: str, title: str) -> list[str]:
    """The lines under a title, after checking that the count next to it is right."""

    [block] = [block for block in printed.split("\n\n") if block.startswith(f"{title}: ")]
    heading, *lines = block.strip().splitlines()
    assert heading == f"{title}: {len(lines)}"
    return [line.removeprefix("  - ") for line in lines]


def test_a_dry_run_shows_everything_and_writes_nothing(database: MigrationDatabase):
    _, account_id = add_host(database)
    lan_id = add_lan(database, "Frag Fest", user_id=account_id)
    claim_id = add_claim(database, lan_id, account_id)
    database.upgrade("head")
    before = database.snapshot()

    printed = run_script()

    assert "Dry run: nothing was written." in printed
    [change] = section(printed, "Changes")
    assert f"Frag Fest (lan, /lans/frag-fest, {lan_id})" in change
    assert str(claim_id) in change
    assert database.snapshot() == before


def test_it_records_the_host_and_the_claim_and_tells_nobody(database: MigrationDatabase):
    profile_id, account_id = add_host(database)
    lan_id = add_lan(database, "Frag Fest", user_id=account_id)
    claim_id = add_claim(database, lan_id, account_id)
    database.upgrade("head")
    before = database.snapshot()

    assert "Written." in run_script("--write")

    after = database.snapshot()
    assert came_from(database, lan_id) == (account_id, profile_id, claim_id)
    claim = claim_row(database, claim_id)
    assert claim["status"] == "approved"
    assert claim["reviewed_at"] > datetime(2026, 12, 1, tzinfo=UTC)
    assert claim["review_note"] == (
        "Approved by hand, before uSync staff reviewed claims on the site."
    )
    assert claim["reason_for_host"] is None
    assert {table for table in after if after[table] != before[table]} == {"events", "event_claims"}

    assert section(run_script("--write"), "Changes") == []
    assert database.snapshot() == after


def test_every_kind_of_listing(database: MigrationDatabase):
    profile_id, account_id = add_host(database)
    listings = [
        add_lan(database, "Frag Fest", user_id=account_id),
        add_lan(database, "Expo", user_id=account_id, game_id=None),
        add_league(database, "Autumn League", user_id=account_id),
        *(
            add_other(database, table, owner=account_id)
            for table in ("league_parent_events", "wager_events", "xp_events")
        ),
    ]
    tournament_id = uuid.uuid4()
    database.insert(
        "events",
        id=tournament_id,
        user_id=account_id,
        event_type="tournament",
        hosting="listed",
        name="Winter Open",
        path="/winter-open",
        game_id=game_id(database),
        starts_at=datetime(2026, 12, 5, 18, tzinfo=UTC),
        team_size=4,
        external_url="https://open.example.com",
    )
    database.insert(
        "tournament_events", event_id=tournament_id, best_of=3, regions=["NA"], skills=["Open"]
    )
    claims = {
        event_id: add_claim(database, event_id, account_id)
        for event_id in [*listings, tournament_id]
    }
    database.upgrade("head")

    run_script("--write")

    for event_id, claim_id in claims.items():
        assert came_from(database, event_id) == (account_id, profile_id, claim_id)
        assert claim_row(database, claim_id)["status"] == "approved"


def test_a_claim_already_marked_approved_keeps_what_its_reviewer_wrote(
    database: MigrationDatabase,
):
    profile_id, account_id = add_host(database)
    reviewed_at = datetime(2026, 11, 3, 15, tzinfo=UTC)
    noted, bare = (add_lan(database, name, user_id=account_id) for name in ("One", "Two"))
    noted_claim = add_claim(
        database, noted, account_id, "approved", review_note="Called them.", reviewed_at=reviewed_at
    )
    bare_claim = add_claim(database, bare, account_id, "approved")
    database.upgrade("head")

    run_script("--write")

    assert came_from(database, noted) == (account_id, profile_id, noted_claim)
    claim = claim_row(database, noted_claim)
    assert (claim["review_note"], claim["reviewed_at"]) == ("Called them.", reviewed_at)
    assert came_from(database, bare) == (account_id, profile_id, bare_claim)
    assert claim_row(database, bare_claim)["reviewed_at"] is not None


def test_an_owner_who_never_claimed_it_gets_no_approved_claim(database: MigrationDatabase):
    profile_id, account_id = add_host(database)
    without_host = add_lan(database, "Frag Fest", user_id=account_id)
    add_claim(database, without_host, account_id, "rejected", reviewed_at=datetime.now(UTC))
    posted = add_lan(database, "Posted", user_id=account_id, host_profile_id=profile_id)
    database.upgrade("head")

    [change] = section(run_script("--write"), "Changes")

    assert str(without_host) in change
    assert "no claim recorded, so it can't be undone" in change
    assert came_from(database, without_host) == (account_id, profile_id, None)
    assert came_from(database, posted) == (account_id, profile_id, None)


def test_a_listing_that_shows_its_host_still_gets_its_claim(database: MigrationDatabase):
    profile_id, account_id = add_host(database)
    lan_id = add_lan(database, "Frag Fest", user_id=account_id, host_profile_id=profile_id)
    claim_id = add_claim(database, lan_id, account_id)
    database.upgrade("head")

    run_script("--write")

    assert came_from(database, lan_id) == (account_id, profile_id, claim_id)


def test_an_owner_without_a_host_profile_waits_until_they_have_one(database: MigrationDatabase):
    account_id = uuid.uuid4()
    database.insert("users", id=account_id, email="organizer@example.com")
    lan_id = add_lan(database, "Frag Fest", user_id=account_id)
    claim_id = add_claim(database, lan_id, account_id)
    database.upgrade("head")
    before = database.snapshot()

    printed = run_script("--write")

    [left_alone] = section(printed, "Left alone: the owner has no host profile")
    assert str(lan_id) in left_alone
    assert "organizer@example.com" in left_alone
    [waiting] = section(printed, "Left alone: waiting claims")
    assert str(claim_id) in waiting
    assert database.snapshot() == before

    profile_id = uuid.uuid4()
    database.insert(
        "profiles",
        id=profile_id,
        public_id="organizer",
        account_id=account_id,
        type="host",
        username="organizer",
        canonical_username="organizer",
    )
    run_script("--write")
    assert came_from(database, lan_id) == (account_id, profile_id, claim_id)


def test_every_other_waiting_claim_is_left_alone_and_listed(database: MigrationDatabase):
    _, owner_id = add_host(database)
    _, other_id = add_host(database)
    ownerless = add_lan(database, "Ownerless", verified=True)
    owned = add_lan(database, "Owned", user_id=owner_id)
    cancelled = add_lan(database, "Cancelled", cancelled_at=datetime(2026, 12, 1, tzinfo=UTC))
    add_claim(database, owned, owner_id)
    hosted = uuid.uuid4()
    database.insert(
        "events",
        id=hosted,
        user_id=owner_id,
        event_type="tournament",
        hosting="hosted",
        name="Friday Cup",
        path="/friday-cup",
        game_id=game_id(database),
        team_size=4,
        starts_at=datetime(2027, 3, 5, 18, tzinfo=UTC),
    )
    database.insert(
        "bracket_events",
        id=uuid.uuid4(),
        event_id=hosted,
        public_id="evt-friday",
        format="single_elim",
        best_of=3,
    )
    claims = {
        add_claim(database, ownerless, other_id): "nobody owns it",
        add_claim(database, owned, other_id): "another account owns it",
        add_claim(database, hosted, owner_id): "the event is hosted by now",
        add_claim(database, cancelled, other_id): "the event is cancelled by now",
    }
    database.upgrade("head")
    before = {claim_id: claim_row(database, claim_id) for claim_id in claims}

    waiting = section(run_script("--write"), "Left alone: waiting claims")

    assert len(waiting) == len(claims)
    for claim_id, reason in claims.items():
        [line] = [line for line in waiting if str(claim_id) in line]
        assert reason in line
        assert claim_row(database, claim_id) == before[claim_id]
    assert came_from(database, ownerless) == (None, None, None)
    assert came_from(database, hosted) == (owner_id, None, None)


async def test_divisions_come_with_their_parents_claim_only_if_nothing_else_explains_them(
    database: MigrationDatabase, client: httpx.AsyncClient
):
    profile_id, account_id = add_host(database)
    other_profile_id, other_id = add_host(database)
    parent = add_other(database, "league_parent_events", owner=account_id, name="Scholars League")

    def division(name: str, **columns: object) -> uuid.UUID:
        return add_league(database, name, group="Scholars League", **columns)

    given = division("Given", user_id=account_id)
    claimed = division("Claimed", user_id=account_id)
    posted = division("Posted", user_id=account_id, host_profile_id=profile_id)
    others = division("Others", user_id=other_id)
    ownerless = division("Ownerless")
    parents_claim = add_claim(database, parent, account_id)
    own_claim = add_claim(database, claimed, account_id)
    waiting_claim = add_claim(database, ownerless, account_id)
    database.upgrade("head")

    printed = run_script("--write")

    assert came_from(database, parent) == (account_id, profile_id, parents_claim)
    assert came_from(database, given) == (account_id, profile_id, parents_claim)
    assert came_from(database, claimed) == (account_id, profile_id, own_claim)
    assert came_from(database, posted) == (account_id, profile_id, None)
    assert came_from(database, others) == (other_id, other_profile_id, None)
    assert came_from(database, ownerless) == (None, None, None)
    [nobodys] = section(
        printed, "Left alone: divisions nobody owns, of a League Parent with an owner"
    )
    assert str(ownerless) in nobodys
    assert claim_row(database, waiting_claim)["status"] == "pending"

    # What was recorded is what the Claims tab needs to undo it.
    staff = await create_staff()
    to_take_back = json_object(await to_undo(client, parents_claim, staff))
    assert [each["listing"]["name"] for each in to_take_back["divisions"]] == ["Given"]
    assert (await undo(client, parents_claim, staff, included=[given])).status_code == 204
    assert came_from(database, given) == (None, None, None)


def test_an_owned_parent_without_a_claim_gives_its_divisions_none(database: MigrationDatabase):
    profile_id, account_id = add_host(database)
    parent = add_other(database, "league_parent_events", owner=account_id, name="Scholars League")
    division = add_league(database, "Given", group="Scholars League", user_id=account_id)
    database.upgrade("head")

    run_script("--write")

    assert came_from(database, parent) == (account_id, profile_id, None)
    assert came_from(database, division) == (account_id, profile_id, None)


def test_it_lists_what_loses_its_badge_and_header_image(database: MigrationDatabase):
    _, unverified_id = add_host(database)
    _, verified_id = add_host(database)
    verify(database, verified_id)
    header = "https://images.example.com/header.png"
    both = add_lan(database, "Both", user_id=unverified_id, verified=True, header_img=header)
    badge = add_lan(database, "Badge", user_id=unverified_id, verified=True)
    add_lan(database, "Never Verified", user_id=unverified_id, header_img=header)
    add_lan(database, "Verified Host", user_id=verified_id, verified=True, header_img=header)
    # A platform's own Header Image shows either way.
    wager = add_other(database, "wager_events", owner=unverified_id, verified=True)
    database.upgrade("head")

    printed = run_script()

    losing = section(printed, "Loses its Verified badge")
    assert len(losing) == 3
    for event_id in (both, badge, wager):
        assert any(str(event_id) in line for line in losing)
    [header_too] = section(printed, "Loses its Header Image too")
    assert str(both) in header_too


def test_it_reports_what_it_doesnt_expect_instead_of_guessing(database: MigrationDatabase):
    profile_id, account_id = add_host(database)
    other_profile_id, other_id = add_host(database)
    someone_elses_host = add_lan(
        database, "Mismatch", user_id=account_id, host_profile_id=other_profile_id
    )
    host_only = add_lan(database, "Host Only", host_profile_id=profile_id)
    twice = add_lan(database, "Twice", user_id=account_id)
    for status in ("pending", "approved"):
        add_claim(database, twice, account_id, status, reviewed_at=datetime.now(UTC))
    lost = add_lan(database, "Lost", user_id=account_id, host_profile_id=profile_id)
    lost_claim = add_claim(database, lost, other_id, "approved", reviewed_at=datetime.now(UTC))
    never_timed = add_claim(database, lost, other_id, "rejected")
    broken = uuid.uuid4()
    database.insert("events", id=broken, event_type="WAGER", user_id=account_id)
    database.upgrade("head")

    printed = run_script("--write")

    unexpected = section(printed, "Left alone: unexpected, look at each")
    for found, problem in (
        (someone_elses_host, "shows a host that isn't its owner"),
        (host_only, "has no owner, but a host"),
        (twice, "has 2 claims on it"),
        (lost_claim, "its claimant doesn't own it"),
        (never_timed, "with no review time"),
        (broken, "no platform or League Parent goes with it"),
    ):
        assert any(str(found) in line and problem in line for line in unexpected), unexpected
    assert came_from(database, someone_elses_host) == (account_id, other_profile_id, None)
    assert came_from(database, host_only) == (None, profile_id, None)
    # Its host is certain, and only the claim isn't.
    assert came_from(database, twice) == (account_id, profile_id, None)
    assert came_from(database, broken) == (account_id, None, None)


def test_nothing_is_written_if_a_listing_changes_meanwhile(database: MigrationDatabase):
    _, account_id = add_host(database)
    first, second = (add_lan(database, name, user_id=account_id) for name in ("One", "Two"))
    add_claim(database, first, account_id)
    database.upgrade("head")

    with closing(connect()) as connection, connection.cursor() as cursor:
        connection.autocommit = False
        cursor.execute("UPDATE public.events SET user_id = NULL WHERE id = %s", [second])
        script = start("--write")
        wait_until_blocked(database)
        connection.commit()
        before = database.snapshot()
        _, errors = script.communicate(timeout=60)

    assert script.returncode == 1
    assert "Nothing was written. Run it again." in errors
    assert database.snapshot() == before
