import shutil
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import psycopg2.extensions
from psycopg2 import sql
from psycopg2.extras import RealDictCursor, register_uuid

from tests.support.local_database import (
    BACKEND_DIR,
    connect,
    migrate,
    run_alembic,
    wipe_at_any_revision,
)

# Runs a migration over rows from before it: start at the old revision, add rows, upgrade,
# compare, downgrade. Use raw SQL only, as the app's models describe the newest schema.

Row = dict[str, Any]
# Every table's rows, in a fixed order, by table name.
Snapshot = dict[str, list[Row]]


class MigrationDatabase:
    """The test database at some revision. Get one from database_at()."""

    def __init__(self, connection: psycopg2.extensions.connection, scripts: Path) -> None:
        self._connection = connection
        self._scripts = scripts

    def execute(self, statement: str | sql.Composable, values: Any = None) -> None:
        with self._connection.cursor() as cursor:
            cursor.execute(statement, values)

    def rows(self, query: str | sql.Composable, values: Any = None) -> list[Row]:
        with self._connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(query, values)
            return [dict(row) for row in cursor.fetchall()]

    def insert(self, table: str, **values: Any) -> None:
        """Adds one row. Wrap a jsonb value in psycopg2.extras.Json."""

        self.execute(
            sql.SQL("INSERT INTO public.{} ({}) VALUES ({})").format(
                sql.Identifier(table),
                sql.SQL(", ").join(map(sql.Identifier, values)),
                sql.SQL(", ").join(sql.Placeholder() * len(values)),
            ),
            list(values.values()),
        )

    def snapshot(self, *tables: str) -> Snapshot:
        """These tables' rows, or every public table's, alembic_version included."""

        names = tables or [
            row["tablename"]
            for row in self.rows("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        ]
        return {
            name: [
                row["contents"]
                for row in self.rows(
                    sql.SQL(
                        "SELECT to_jsonb(t) AS contents FROM public.{} t ORDER BY to_jsonb(t)::text"
                    ).format(sql.Identifier(name))
                )
            ]
            for name in names
        }

    def replace_data_file(self, name: str, contents: str) -> None:
        """
        Gives a migration other data than the file it ships with. Only this test's copy of the
        migrations changes, so there's no setting that could reach prod.
        """

        path = self._scripts / "alembic" / "versions" / name
        if not path.exists():
            raise FileNotFoundError(path)
        path.write_text(contents)

    def upgrade(self, revision: str) -> str:
        """Returns what the migrations printed."""

        return self._migrate("upgrade", revision)

    def downgrade(self, revision: str) -> None:
        self._migrate("downgrade", revision)

    def refused_upgrade(self, revision: str) -> str:
        """The error of an upgrade that has to stop, after checking that it changed nothing."""

        before = self.snapshot()
        completed = run_alembic("upgrade", revision, config=self._scripts / "alembic.ini")
        assert completed.returncode != 0, f"The upgrade to {revision} didn't stop"
        assert self.snapshot() == before
        return completed.stderr

    def _migrate(self, direction: str, revision: str) -> str:
        completed = run_alembic(direction, revision, config=self._scripts / "alembic.ini")
        assert completed.returncode == 0, completed.stderr
        return completed.stdout


@contextmanager
def database_at(revision: str) -> Iterator[MigrationDatabase]:
    """
    The empty test database, taken back to this revision. Afterwards it's emptied and put back on
    the newest one, even if the test failed.
    """

    with TemporaryDirectory() as folder, closing(connect()) as connection:
        scripts = Path(folder)
        shutil.copy(BACKEND_DIR / "alembic.ini", scripts)
        shutil.copytree(BACKEND_DIR / "alembic", scripts / "alembic")
        register_uuid(conn_or_curs=connection)
        database = MigrationDatabase(connection, scripts)
        try:
            database.downgrade(revision)
            yield database
        finally:
            wipe_at_any_revision()
            migrate()
