import os
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Protocol

import psycopg2
import pytest

from tests.support.local_database import (
    BACKEND_DIR,
    DATABASE,
    DatabaseNotBuiltError,
    connect,
    run_database,
)

# These start real runs of one tiny example, in run_examples/.


def start_example(
    environment: dict[str, str], workers: int = 0, options: tuple[str, ...] = ()
) -> subprocess.Popen[str]:
    """Without workers, its one test runs in the run's own process, as in a normal local run."""

    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "pytest",
            f"-n{workers}",
            *options,
            "tests/run_examples/adds_an_account.py",
        ],
        cwd=BACKEND_DIR,
        env=os.environ | {"RUN_EXAMPLE_TESTS": str(workers or 1)} | environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


class ExampleRun:
    """A pytest run of its own, which waits in the middle of its tests until it's told to finish."""

    def __init__(self, folder: Path, workers: int) -> None:
        folder.mkdir()
        self._folder = folder
        self._process = start_example({"RUN_EXAMPLE_FOLDER": str(folder)}, workers)

    def database(self, worker: int = 0) -> str:
        """The database a worker is using, once its test has added an account there."""

        name = self._folder / f"database-{worker}"
        deadline = time.monotonic() + 60
        while not name.exists():
            if self._process.poll() is not None or time.monotonic() > deadline:
                self.kill()
                pytest.fail(f"The run didn't reach its test: {self._process.stdout.read()}")
            time.sleep(0.05)
        return name.read_text()

    def built_database(self) -> str:
        """The one its workers' databases were copied from. Ask after database()."""

        return (self._folder / "built").read_text()

    def finish(self, result: str = "pass") -> tuple[int, str]:
        """Lets its tests end with this result. Returns the run's exit code and output."""

        (self._folder / "finish").write_text(result)
        output, _ = self._process.communicate(timeout=60)
        return self._process.returncode, output

    def kill(self) -> None:
        self._process.kill()
        self._process.wait()


class StartRun(Protocol):
    def __call__(self, workers: int = 0) -> ExampleRun: ...


@pytest.fixture
def start_run(tmp_path: Path) -> Iterator[StartRun]:
    runs: list[ExampleRun] = []

    def start(workers: int = 0) -> ExampleRun:
        runs.append(ExampleRun(tmp_path / str(len(runs)), workers))
        return runs[-1]

    yield start
    for run in runs:
        run.kill()


def local_postgres() -> psycopg2.extensions.connection:
    """The developer's own database, which runs must leave alone."""

    return connect("postgres")


def databases() -> set[str]:
    with closing(local_postgres()) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT datname FROM pg_database")
        return {name for (name,) in cursor.fetchall()}


@pytest.fixture
def developers_table() -> Iterator[str]:
    """A table with one row in the developer's own database. A wipe there would empty it."""

    table = f"kept_by_test_runs_{uuid.uuid4().hex}"
    with closing(local_postgres()) as connection, connection.cursor() as cursor:
        cursor.execute(f"CREATE TABLE public.{table} AS SELECT 1 AS id")
        try:
            yield table
        finally:
            cursor.execute(f"DROP TABLE public.{table}")


def test_two_runs_at_once_dont_see_each_others_rows(start_run: StartRun):
    first, second = start_run(), start_run()
    names = {first.database(), second.database()}

    results = [first.finish(), second.finish()]

    assert [code for code, _ in results] == [0, 0], results
    assert len(names) == 2
    assert not names & {DATABASE, "postgres"}


def test_a_run_leaves_the_developers_database_alone(start_run: StartRun, developers_table: str):
    run = start_run()
    run.database()
    code, output = run.finish()

    assert code == 0, output
    with closing(local_postgres()) as connection, connection.cursor() as cursor:
        cursor.execute(f"SELECT count(*) FROM public.{developers_table}")
        assert cursor.fetchone() == (1,)


@pytest.mark.parametrize(("result", "exit_code"), [("pass", 0), ("fail", 1)])
def test_a_runs_database_is_gone_after_it_ends(start_run: StartRun, result: str, exit_code: int):
    run = start_run()
    name = run.database()
    assert name in databases()

    code, output = run.finish(result)

    assert code == exit_code, output
    assert name not in databases()


@pytest.mark.parametrize(("result", "exit_code"), [("pass", 0), ("fail", 1)])
def test_each_worker_has_a_copy_of_the_runs_database_until_the_run_ends(
    start_run: StartRun, result: str, exit_code: int
):
    run = start_run(workers=2)
    names = {run.database(worker=0), run.database(worker=1), run.built_database()}
    assert len(names) == 3
    assert names <= databases()

    code, output = run.finish(result)

    assert code == exit_code, output
    assert not names & databases()


def test_the_next_run_drops_a_killed_runs_database_but_not_a_live_runs(start_run: StartRun):
    killed, live = start_run(), start_run()
    killed_name, live_name = killed.database(), live.database()
    assert {killed_name, live_name} <= databases()
    killed.kill()

    following = start_run()
    following.database()

    assert killed_name not in databases()
    # This test's own run is live too.
    assert {live_name, DATABASE} <= databases()
    for run in (live, following):
        code, output = run.finish()
        assert code == 0, output


@pytest.mark.parametrize(
    ("environment", "reason"),
    [
        # Without Docker on the path, there's no way to copy Supabase's schema.
        ({"PATH": ""}, "Couldn't run Docker"),
        # Makes Postgres refuse to create a database.
        ({"PGOPTIONS": "-c default_transaction_read_only=on"}, "Couldn't create the test database"),
    ],
    ids=["no Docker", "Postgres refuses"],
)
def test_a_database_that_cant_be_built_stops_the_run_with_the_reason(
    environment: dict[str, str], reason: str
):
    run = start_example(environment)
    output, _ = run.communicate(timeout=60)

    assert run.returncode == 1, output
    assert reason in output
    assert "Traceback" not in output


def test_a_worker_that_cant_copy_the_database_stops_the_run_with_the_reason():
    run = start_example({}, workers=2, options=("-p", "tests.run_examples.no_database_to_copy"))
    output, _ = run.communicate(timeout=60)

    assert run.returncode != 0, output
    assert "Couldn't create the test database" in output
    assert "Traceback" not in output


def test_a_run_wont_share_or_drop_a_live_runs_database():
    # This test's own run holds the lock for this name.
    with pytest.raises(DatabaseNotBuiltError, match=DATABASE), run_database():
        pytest.fail("Two runs shared a database")

    assert DATABASE in databases()
