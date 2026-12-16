import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import psycopg2
from sqlalchemy import URL, make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine

# Runs delete everything in this database. Never add an override (ADR backend-0004).
HOST = "127.0.0.1"
PORT = 54322
APP_URL = f"postgresql+asyncpg://postgres:postgres@{HOST}:{PORT}/postgres"
MIGRATIONS_URL = f"postgresql://postgres:postgres@{HOST}:{PORT}/postgres"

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

# Postgres stops at 1600 columns per table, and still counts dropped ones. Every migration test adds
# some again, about 800 to `events` in a full run, so a run has to start well below the limit.
COLUMNS_FOR_A_RUN = 1000
MAX_COLUMNS = 1600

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


class NotLocalDatabaseError(Exception):
    pass


def require_local(url: URL) -> None:
    # A query string can name another host, so none is allowed.
    if (url.host, url.port) != (HOST, PORT) or url.query:
        raise NotLocalDatabaseError(
            f"Tests only migrate or wipe {HOST}:{PORT}, not {url.host}:{url.port}"
        )


def run_alembic(
    *arguments: str, url: str = MIGRATIONS_URL, config: Path = BACKEND_DIR / "alembic.ini"
) -> subprocess.CompletedProcess[str]:
    """Runs Alembic on the local database. The caller checks whether it worked."""

    require_local(make_url(url))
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


def connect() -> psycopg2.extensions.connection:
    """For raw SQL at any schema revision. Each statement commits on its own."""

    # hostaddr, so PGHOSTADDR can't send this to another server.
    connection = psycopg2.connect(MIGRATIONS_URL, hostaddr=HOST)
    connection.autocommit = True
    return connection


def wipe_if_migrated() -> None:
    with closing(connect()) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('public.alembic_version') IS NOT NULL")
        if cursor.fetchone() == (True,):
            cursor.execute(WIPE)


# Set for the rest of a run, and for any pytest its tests start (test_setup.py does).
IN_A_RUN = "USYNC_TEST_RUN"


def reset_if_columns_run_out() -> None:
    """
    Recreates the local Supabase database if a full run could reach Postgres's column limit, as
    nothing else gives dropped columns back. Unlike wiping, this also empties the schemas that
    aren't ours, so local logins and stored files go too. Only does anything at the start of a run,
    as a pytest started by a test would reset the database that test is using.
    """

    if IN_A_RUN in os.environ:
        return
    os.environ[IN_A_RUN] = "yes"

    with closing(connect()) as connection, connection.cursor() as cursor:
        cursor.execute(
            "SELECT coalesce(max(attnum), 0) FROM pg_attribute"
            " JOIN pg_class ON pg_class.oid = attrelid"
            " WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"
        )
        [columns] = cursor.fetchone() or (0,)
    if columns > MAX_COLUMNS - COLUMNS_FOR_A_RUN:
        subprocess.run(
            ["supabase", "db", "reset", "--local"],
            cwd=BACKEND_DIR,
            capture_output=True,
            text=True,
            check=True,
        )


async def wipe(engine: AsyncEngine) -> None:
    require_local(engine.url)
    async with engine.begin() as connection:
        await connection.execute(text(WIPE))
