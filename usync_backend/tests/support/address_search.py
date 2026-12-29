from datetime import timedelta

import httpx
from sqlalchemy.dialects.postgresql import insert

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.address_lookup import AddressLookupSchedule
from tests.support.accounts import Account


async def search_address(client: httpx.AsyncClient, host: Account, address: str) -> httpx.Response:
    return await client.post("/addresses/search", json={"address": address}, headers=host.headers)


async def next_lookup_in(wait: timedelta) -> None:
    """As if uSync's other servers had already taken every turn until then."""

    next_request_at = clock.now() + wait
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            insert(AddressLookupSchedule)
            .values(next_request_at=next_request_at)
            .on_conflict_do_update(
                index_elements=[AddressLookupSchedule.id],
                set_={"next_request_at": next_request_at},
            )
        )
