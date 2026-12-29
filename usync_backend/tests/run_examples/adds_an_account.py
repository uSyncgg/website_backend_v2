import asyncio
import os
from pathlib import Path

from sqlalchemy import func, select, text

from app.core.db import AsyncSessionLocal
from app.models.users import UsersParent
from tests.support.accounts import create_account


# Run by test_run_databases.py; the file's name keeps it out of normal runs.
async def test_sees_only_its_own_account():
    """
    Adds an account, tells the test that started this run which database it's in, and waits for
    that test to let it finish.
    """

    folder = Path(os.environ["RUN_EXAMPLE_FOLDER"])
    await create_account()
    async with AsyncSessionLocal() as db:
        database = await db.scalar(text("SELECT current_database()"))
    (folder / "database.part").write_text(str(database))
    (folder / "database.part").rename(folder / "database")

    async with asyncio.timeout(60):
        while not (folder / "finish").exists():
            await asyncio.sleep(0.05)

    async with AsyncSessionLocal() as db:
        assert await db.scalar(select(func.count()).select_from(UsersParent)) == 1
    assert (folder / "finish").read_text() == "pass"
