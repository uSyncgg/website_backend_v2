import os
import re
import secrets
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import psycopg2
from sqlalchemy import URL, make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine

# Each process that imports this gets a database of its own, which run_database() creates and drops.
# Tests delete everything in it. Never add an override for any of these (ADR backend-0004).
HOST = "127.0.0.1"
PORT = 54322
DATABASE_ID = secrets.token_hex(7)
DATABASE = f"usync_test_{DATABASE_ID}"
TEST_DATABASE_NAME = re.compile(r"usync_test_([0-9a-f]{14})")
APP_URL = f"postgresql+asyncpg://postgres:postgres@{HOST}:{PORT}/{DATABASE}"
MIGRATIONS_URL = f"postgresql://postgres:postgres@{HOST}:{PORT}/{DATABASE}"

BACKEND_DIR = Path(__file__).resolve().parents[2]

# Only migrations write to these tables. A migration that seeds a new one must add it here.
REFERENCE_TABLES = (
    "bracket_formats",
    "game_modes",
    "game_title_modes",
    "game_titles",
    "games",
    "rulesets",
)

# Copies the schema Supabase sets up, without any rows, into the database named in $1. Cloning
# `postgres` isn't possible, as Supabase's services are always connected to it. Policies and
# database-wide default permissions are left out because only our migrations add them, and the ones
# in `postgres` can be from another branch.
COPY_SUPABASE_SCHEMA = """
set -e
folder=$(mktemp -d)
trap 'rm -rf "$folder"' EXIT
pg_dump -U supabase_admin --format=custom --schema-only --exclude-schema=public \\
    --exclude-schema=cron --exclude-extension=pg_cron --file="$folder/dump" postgres
pg_restore --list "$folder/dump" > "$folder/everything"
grep -vE ' (POLICY|DEFAULT ACL -) ' "$folder/everything" > "$folder/contents"
pg_restore -U supabase_admin --exit-on-error --use-list="$folder/contents" --dbname="$1" "$folder/dump"
"""

# replica turns every trigger off, foreign keys included, until this transaction ends.
WIPE = f"""
DO $$
DECLARE
    table_name text;
BEGIN
    SET LOCAL session_replication_role = replica;
    SET LOCAL lock_timeout = '10s';
    FOR table_name IN
        SELECT tablename FROM pg_tables
        WHERE schemaname = 'public'
        AND tablename NOT IN ('alembic_version', 'ledger_accounts', {", ".join(f"'{table}'" for table in REFERENCE_TABLES)})
    LOOP
        EXECUTE format('DELETE FROM public.%I', table_name);
    END LOOP;
    DELETE FROM public.ledger_accounts WHERE type NOT IN ('platform_revenue', 'external');
    UPDATE public.ledger_accounts SET balance_cents = 0;
END $$
"""


class NotTestDatabaseError(Exception):
    pass


class DatabaseNotBuiltError(Exception):
    """Says what to fix."""


def require_test_database(url: URL) -> None:
    # A query string can name another host, so none is allowed.
    if (
        (url.host, url.port) != (HOST, PORT)
        or url.query
        or not TEST_DATABASE_NAME.fullmatch(url.database or "")
    ):
        raise NotTestDatabaseError(
            f"Tests only migrate or wipe a test run's database on {HOST}:{PORT},"
            f" not {url.database} on {url.host}:{url.port}"
        )


def run_alembic(
    *arguments: str, url: str = MIGRATIONS_URL, config: Path = BACKEND_DIR / "alembic.ini"
) -> subprocess.CompletedProcess[str]:
    """Runs Alembic on a test run's database. The caller checks whether it worked."""

    require_test_database(make_url(url))
    # PGHOSTADDR and friends would override the host in the URL.
    environment = {name: value for name, value in os.environ.items() if not name.startswith("PG")}
    # A separate process, because Alembic's logging setup silences the app's loggers.
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(config), *arguments],
        cwd=BACKEND_DIR,
        env=environment | {"SUPABASE_CONNECTION_URL": url, "PYTHON_DOTENV_DISABLED": "1"},
        capture_output=True,
        text=True,
        check=False,
    )


def migrate(url: str = MIGRATIONS_URL) -> None:
    completed = run_alembic("upgrade", "head", url=url)
    if completed.returncode != 0:
        print(completed.stderr, file=sys.stderr)
    completed.check_returncode()


def connect(database: str = DATABASE, user: str = "postgres") -> psycopg2.extensions.connection:
    """For raw SQL at any schema revision. Each statement commits on its own."""

    # hostaddr, so PGHOSTADDR can't send this to another server.
    connection = psycopg2.connect(MIGRATIONS_URL, hostaddr=HOST, dbname=database, user=user)
    connection.autocommit = True
    return connection


@contextmanager
def run_database(copy_of: str | None = None) -> Iterator[None]:
    """
    This process's own database, on its branch's newest migration. Dropped at the end.

    A run with parallel workers builds one, and each worker's is a copy of it, which is quicker.
    Nothing can be connected to it while it's copied.

    Postgres allows 1600 columns per table, counting dropped ones, and the migration tests add about
    800 to `events` in one run. A new database starts the count again.
    """

    try:
        # Never closed early: its lock shows other runs that this one is alive. A superuser, to
        # drop a database that a killed run's schema copy, also a superuser, is still connected to.
        server = connect("postgres", user="supabase_admin")
    except psycopg2.OperationalError as error:
        raise DatabaseNotBuiltError(
            f"Couldn't reach the local database. Is `supabase start` running?\n{error}"
        ) from error
    with closing(server):
        # Taken before the database exists, so another run can't mistake it for a leftover.
        if not _take_lock(server, DATABASE_ID):
            raise DatabaseNotBuiltError(
                f"Another test process is already using {DATABASE}. Start this one again."
            )
        try:
            _drop_leftovers(server)
            _create(server, copy_of or "template0")
        except psycopg2.Error as error:
            raise DatabaseNotBuiltError(f"Couldn't create the test database: {error}") from error
        try:
            if copy_of is None:
                _fill()
            yield
        finally:
            _drop(server, DATABASE)


def _create(server: psycopg2.extensions.connection, template: str) -> None:
    with server.cursor() as cursor:
        cursor.execute(f"CREATE DATABASE {DATABASE} OWNER postgres TEMPLATE {template}")


def _fill() -> None:
    try:
        _copy_supabase_schema()
        migrate()
    except FileNotFoundError as error:
        raise DatabaseNotBuiltError(
            "Couldn't run Docker, which building the test database needs. Is it installed?"
        ) from error
    except subprocess.CalledProcessError as error:
        raise DatabaseNotBuiltError(
            f"Couldn't build the test database: {error}\n{error.stderr}"
        ) from error


def _copy_supabase_schema() -> None:
    def docker(*arguments: str) -> str:
        return subprocess.run(
            ["docker", *arguments], capture_output=True, text=True, check=True
        ).stdout

    # Postgres's own tools have to match its version, so this uses the ones in its container.
    container = docker("ps", "--filter", f"publish={PORT}", "--format", "{{.Names}}").strip()
    if not container:
        raise DatabaseNotBuiltError(
            f"No Docker container has port {PORT}. Is `supabase start` running?"
        )
    docker("exec", container, "sh", "-c", COPY_SUPABASE_SCHEMA, "sh", DATABASE)


def _take_lock(server: psycopg2.extensions.connection, database_id: str) -> bool:
    """Postgres frees it when the connection ends, even if the run is killed."""

    with server.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", (int(database_id, 16),))
        return cursor.fetchone() == (True,)


def _drop_leftovers(server: psycopg2.extensions.connection) -> None:
    """Drops the databases of runs that are no longer alive."""

    with server.cursor() as cursor:
        cursor.execute("SELECT datname FROM pg_database")
        names = [name for (name,) in cursor.fetchall()]
    for name in names:
        test_database = TEST_DATABASE_NAME.fullmatch(name)
        if test_database and _take_lock(server, test_database[1]):
            _drop(server, name)


def _drop(server: psycopg2.extensions.connection, name: str) -> None:
    with server.cursor() as cursor:
        # FORCE, as what a killed run started can still be connected.
        cursor.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def wipe_at_any_revision() -> None:
    with closing(connect()) as connection, connection.cursor() as cursor:
        cursor.execute(WIPE)


async def wipe(engine: AsyncEngine) -> None:
    require_test_database(engine.url)
    async with engine.begin() as connection:
        await connection.execute(text(WIPE))
