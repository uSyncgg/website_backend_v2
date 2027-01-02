import os
import pty
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
import pytest
from sqlalchemy import make_url

from scripts.record_hand_approved_claims import names_the_database
from tests.support.accounts import create_staff
from tests.support.claim_review import to_undo, undo
from tests.support.local_database import APP_URL, BACKEND_DIR, connect
from tests.support.migration_events import add_host, add_listed_lan, game_id
from tests.support.migrations import MigrationDatabase, Row, database_at
from tests.support.old_listings import OLD_PARENT, OLD_PLATFORM
from tests.support.responses import json_object

# scripts/record_hand_approved_claims.py, run as Matt runs it, on rows from before the migration for
# reviewing Event Claims.

BEFORE = "d7f1a4c86e35"
DIVISIONS_TO_SETTLE = "Left alone: divisions that may have come with their League Parent's claim"
SETTINGS = {"ASYNC_SUPABASE_CONNECTION_URL": APP_URL}
# Nothing answers there.
OTHER_DATABASE = "postgresql+asyncpg://postgres:postgres@127.0.0.1:1/elsewhere"
# None of the app's other settings, so the script can't need one its --env-file may not have. The last
# one is only in case the script forgets it: no test may ever read .env.
SHELL = {
    "PATH": os.environ["PATH"],
    "ASYNC_SUPABASE_CONNECTION_URL": OTHER_DATABASE,
    "PYTHON_DOTENV_DISABLED": "1",
}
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


@contextmanager
def started(
    *arguments: str, types: str | None = "postgres", settings: Mapping[str, str] = SETTINGS
) -> Iterator[subprocess.Popen[str]]:
    """
    The script with these settings in its --env-file, and another database in the shell.

    ::param types what's typed in its terminal, None for no terminal
    """

    terminal, script_side = pty.openpty()
    try:
        with TemporaryDirectory() as folder:
            env_file = Path(folder) / "env"
            env_file.write_text("".join(f"{name}={value}\n" for name, value in settings.items()))
            if types is not None:
                os.write(terminal, f"{types}\n".encode())
            with subprocess.Popen(
                [sys.executable, str(SCRIPT), "--env-file", str(env_file), *arguments],
                cwd=BACKEND_DIR,
                env=SHELL,
                stdin=script_side if types is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as process:
                yield process
    finally:
        os.close(terminal)
        os.close(script_side)


def run_script(*arguments: str) -> str:
    """What it printed."""

    with started(*arguments) as process:
        printed, errors = process.communicate(timeout=60)
    assert process.returncode == 0, errors
    return printed


def refused_run(
    *arguments: str, types: str | None = "postgres", settings: Mapping[str, str] = SETTINGS
) -> tuple[str, str]:
    """What it printed, and its error."""

    with started(*arguments, types=types, settings=settings) as process:
        printed, errors = process.communicate(timeout=60)
    assert process.returncode == 1, printed
    return printed, errors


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
        with started("--write") as script:
            wait_until_blocked(database)
            connection.commit()
            before = database.snapshot()
            _, errors = script.communicate(timeout=60)

    assert script.returncode == 1
    assert "Nothing was written. Run it again." in errors
    assert database.snapshot() == before


def test_a_division_waits_while_its_parents_claim_isnt_settled(database: MigrationDatabase):
    profile_id, account_id = add_host(database)
    parent = add_other(database, "league_parent_events", owner=account_id, name="Scholars League")
    division = add_league(database, "Given", group="Scholars League", user_id=account_id)
    approved = add_claim(database, parent, account_id, "approved", reviewed_at=datetime.now(UTC))
    spare = add_claim(database, parent, account_id)
    database.upgrade("head")

    [waiting] = section(run_script("--write"), DIVISIONS_TO_SETTLE)
    assert str(division) in waiting
    assert came_from(database, division) == (account_id, None, None)

    database.execute(
        "UPDATE public.event_claims SET status = 'rejected', reviewed_at = now() WHERE id = %s",
        [spare],
    )
    assert section(run_script("--write"), DIVISIONS_TO_SETTLE) == []
    assert came_from(database, parent) == (account_id, profile_id, approved)
    assert came_from(database, division) == (account_id, profile_id, approved)


def test_a_division_settled_after_its_parent_still_comes_with_the_parents_claim(
    database: MigrationDatabase,
):
    profile_id, account_id = add_host(database)
    parent = add_other(database, "league_parent_events", owner=account_id, name="Scholars League")
    division = add_league(database, "Given", group="Scholars League", user_id=account_id)
    parents_claim = add_claim(database, parent, account_id)
    for status in ("pending", "approved"):
        add_claim(database, division, account_id, status, reviewed_at=datetime.now(UTC))
    database.upgrade("head")

    run_script("--write")
    assert came_from(database, parent) == (account_id, profile_id, parents_claim)
    assert came_from(database, division) == (account_id, None, None)

    database.execute(
        "UPDATE public.event_claims SET status = 'rejected' WHERE event_id = %s", [division]
    )
    run_script("--write")
    assert came_from(database, division) == (account_id, profile_id, parents_claim)


async def test_undoing_a_parents_claim_offers_a_cancelled_division_too(
    database: MigrationDatabase, client: httpx.AsyncClient
):
    _, account_id = add_host(database)
    parent = add_other(database, "league_parent_events", owner=account_id, name="Scholars League")
    division = add_league(
        database,
        "Given",
        group="Scholars League",
        user_id=account_id,
        cancelled_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    parents_claim = add_claim(database, parent, account_id)
    database.upgrade("head")

    run_script("--write")

    to_take_back = json_object(await to_undo(client, parents_claim, await create_staff()))
    assert [each["listing"]["eventId"] for each in to_take_back["divisions"]] == [str(division)]


def test_a_division_its_owner_may_have_posted_is_listed_and_not_linked(
    database: MigrationDatabase,
):
    profile_id, account_id = add_host(database)
    parent = add_other(database, "league_parent_events", owner=account_id, name="Scholars League")
    division = add_league(
        database,
        "Posted",
        group="Scholars League",
        user_id=account_id,
        host_profile_id=profile_id,
    )
    add_claim(database, parent, account_id)
    database.upgrade("head")

    for _ in range(2):
        [listed] = section(run_script("--write"), DIVISIONS_TO_SETTLE)
        assert str(division) in listed
        assert "its owner may have posted it" in listed
        assert came_from(database, division) == (account_id, profile_id, None)


def test_a_wrong_host_is_reported_even_if_the_owner_has_no_host_profile(
    database: MigrationDatabase,
):
    other_profile_id, _ = add_host(database)
    account_id = uuid.uuid4()
    database.insert("users", id=account_id, email="organizer@example.com")
    lan_id = add_lan(database, "Mismatch", user_id=account_id, host_profile_id=other_profile_id)
    database.upgrade("head")

    printed = run_script()

    [unexpected] = section(printed, "Left alone: unexpected, look at each")
    assert str(lan_id) in unexpected
    assert "shows a host that isn't its owner" in unexpected


def test_it_lists_what_gains_a_badge_and_header_image(database: MigrationDatabase):
    _, verified_id = add_host(database)
    verify(database, verified_id)
    header = "https://images.example.com/header.png"
    both = add_lan(database, "Both", user_id=verified_id, header_img=header)
    badge = add_lan(database, "Badge", user_id=verified_id)
    add_lan(database, "Had It", user_id=verified_id, verified=True, header_img=header)
    # A platform's own Header Image shows already.
    wager = add_other(database, "wager_events", owner=verified_id, verified=False)
    database.upgrade("head")

    printed = run_script()

    gaining = section(printed, "Gains a Verified badge")
    assert len(gaining) == 3
    for event_id in (both, badge, wager):
        assert any(str(event_id) in line for line in gaining)
    [header_too] = section(printed, "Shows its own Header Image from now on")
    assert str(both) in header_too
    assert section(printed, "Loses its Verified badge") == []


def test_it_prints_no_email_of_anyone_with_a_host_profile(database: MigrationDatabase):
    _, owner_id = add_host(database)
    _, other_id = add_host(database)
    no_profile_id = uuid.uuid4()
    database.insert("users", id=no_profile_id, email="claimant@example.com")
    lan_id = add_lan(database, "Frag Fest", user_id=owner_id)
    for account_id in (owner_id, other_id, no_profile_id):
        add_claim(database, lan_id, account_id)
    add_claim(database, lan_id, other_id, "approved")
    twice = add_lan(database, "Twice", user_id=owner_id)
    for status in ("pending", "approved"):
        add_claim(database, twice, owner_id, status)
    database.upgrade("head")

    printed = run_script()

    assert "@" not in printed
    # Who it is can still be looked up.
    assert str(no_profile_id) in printed


@pytest.mark.parametrize(
    "typed", ["elsewhere", "", None], ids=["another", "nothing", "no terminal"]
)
def test_nothing_is_written_until_the_database_is_confirmed(
    database: MigrationDatabase, typed: str | None
):
    _, account_id = add_host(database)
    lan_id = add_lan(database, "Frag Fest", user_id=account_id)
    add_claim(database, lan_id, account_id)
    database.upgrade("head")
    before = database.snapshot()

    printed, errors = refused_run("--write", types=typed)

    assert str(lan_id) in section(printed, "Changes")[0]
    assert "Nothing was written." in errors
    assert database.snapshot() == before


def test_it_only_takes_the_database_from_its_env_file():
    """Every other test here has another database in the shell, which the file's wins over."""

    printed, errors = refused_run(settings={"SUPABASE_URL": "https://supabase.invalid"})

    assert printed == ""
    assert "has no ASYNC_SUPABASE_CONNECTION_URL" in errors


@pytest.mark.parametrize(
    ("url", "typed", "confirmed"),
    [
        ("postgres.abcd@pooler.example.com:6543", "postgres.abcd", True),
        ("postgres.abcd@pooler.example.com:6543", "abcd", True),
        ("postgres.abcd@pooler.example.com:6543", "postgres", False),
        ("postgres.abcd@pooler.example.com:6543", "", False),
        ("postgres@db.abcd.supabase.co:5432", "abcd", True),
        # Every project's is called that.
        ("postgres@db.abcd.supabase.co:5432", "postgres", False),
        ("postgres@127.0.0.1:54322", "postgres", True),
        ("postgres@127.0.0.1:54322", "", False),
    ],
)
def test_what_confirms_a_database(url: str, typed: str, confirmed: bool):
    database = make_url(f"postgresql+asyncpg://{url}/postgres")

    assert names_the_database(typed, database) is confirmed
