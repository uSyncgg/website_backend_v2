import os
import subprocess
import sys
from pathlib import Path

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


def migrate(url: str = MIGRATIONS_URL) -> None:
    require_local(make_url(url))
    # PGHOSTADDR and friends would override the host in the URL.
    environment = {name: value for name, value in os.environ.items() if not name.startswith("PG")}
    # A separate process, because Alembic's logging setup silences the app's loggers.
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND_DIR,
        env=environment | {"SUPABASE_CONNECTION_URL": url, "PYTHON_DOTENV_DISABLED": "1"},
        check=True,
    )


async def wipe(engine: AsyncEngine) -> None:
    require_local(engine.url)
    async with engine.begin() as connection:
        await connection.execute(text(WIPE))
