import asyncio
import os
from pathlib import Path

import pytest
from sqlalchemy import func, select, text

from app.core.db import AsyncSessionLocal
from app.models.users import UsersParent
from tests.support.accounts import create_account


# Run by test_run_databases.py; the file's name keeps it out of normal runs. It has one test per
# worker, and each waits, so no worker can run two of them.
@pytest.mark.parametrize("number", range(int(os.environ["RUN_EXAMPLE_TESTS"])))
async def test_sees_only_its_own_account(number: int, request: pytest.FixtureRequest):
    """
    Adds an account, tells the test that started this run which database it's in, and waits for
    that test to let it finish. A worker also says which database its own was copied from.
    """

    folder = Path(os.environ["RUN_EXAMPLE_FOLDER"])
    if hasattr(request.config, "workerinput"):
        (folder / "built").write_text(request.config.workerinput["built_database"])
    await create_account()
    async with AsyncSessionLocal() as db:
        database = await db.scalar(text("SELECT current_database()"))
    part = folder / f"database-{number}.part"
    part.write_text(str(database))
    part.rename(folder / f"database-{number}")

    async with asyncio.timeout(60):
        while not (folder / "finish").exists():
            await asyncio.sleep(0.05)

    async with AsyncSessionLocal() as db:
        assert await db.scalar(select(func.count()).select_from(UsersParent)) == 1
    assert (folder / "finish").read_text() == "pass"
