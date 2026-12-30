import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import Select, text

from app.core.db import AsyncSessionLocal
from app.models.base import Base


@asynccontextmanager
async def rows_held(rows: Select[Any]) -> AsyncIterator[None]:
    """
    Makes every request that locks these rows wait until this ends. Without it, the first of two
    simultaneous requests can finish before the second one starts.
    """

    async with AsyncSessionLocal.begin() as db:
        await db.execute(rows.with_for_update())
        yield


@asynccontextmanager
async def table_held(table: type[Base]) -> AsyncIterator[None]:
    """rows_held, but for requests that only read the table too."""

    async with AsyncSessionLocal.begin() as db:
        await db.execute(text(f"LOCK TABLE {table.__table__} IN ACCESS EXCLUSIVE MODE"))
        yield


async def requests_waiting(count: int) -> None:
    """Returns once this many requests are waiting for a database lock."""

    async with asyncio.timeout(5):
        while await _waiting_connections() < count:
            await asyncio.sleep(0.02)


async def _waiting_connections() -> int:
    async with AsyncSessionLocal() as db:
        waiting = await db.execute(
            text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
        )
        return waiting.scalar_one()
