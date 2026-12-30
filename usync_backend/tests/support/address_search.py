from datetime import timedelta
from typing import Protocol

import httpx
from sqlalchemy import text, update
from sqlalchemy.dialects.postgresql import insert

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.address_lookup import AddressLookupSchedule
from tests.support.accounts import Account
from tests.support.fake_nominatim import FakeNominatim
from tests.support.responses import json_object

SEARCH_IS_DOWN = "The address search is down right now. Please try again later."
NEITHER_PICKED_NOR_BY_HAND = (
    "Search for the address and pick one of the matches, or enter its city, state and timezone."
)


async def search_address(client: httpx.AsyncClient, host: Account, address: str) -> httpx.Response:
    return await client.post("/addresses/search", json={"address": address}, headers=host.headers)


async def search_address_as_staff(
    client: httpx.AsyncClient, staff: Account, address: str
) -> httpx.Response:
    """The search that also finds Canadian addresses."""

    return await client.post(
        "/admin/addresses/search", json={"address": address}, headers=staff.headers
    )


class Search(Protocol):
    async def __call__(
        self, client: httpx.AsyncClient, account: Account, address: str, /
    ) -> httpx.Response: ...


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


async def let_time_pass_since_lookups(wait: timedelta) -> None:
    """
    As if that long had passed since the last address lookup. Call it after anything that looks an
    address up, or the next lookup waits for its turn.
    """

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(AddressLookupSchedule).values(
                next_request_at=AddressLookupSchedule.next_request_at - wait,
                sweeper_next_try_at=AddressLookupSchedule.sweeper_next_try_at - wait,
            )
        )


async def pick_address(
    client: httpx.AsyncClient, host: Account, draft_id: str, address: str, reference: str
) -> httpx.Response:
    """The host picks one of the matches a search for the address gave, for their draft."""

    return await _pick(client, host, f"/event-drafts/{draft_id}", address, reference)


async def change_address(
    client: httpx.AsyncClient, account: Account, event_id: object, address: str, reference: str
) -> httpx.Response:
    """
    pick_address, for a published LAN.

    ::param event_id the event's own id, or its bracket's public id
    """

    return await _pick(client, account, f"/events/{event_id}", address, reference)


async def _pick(
    client: httpx.AsyncClient, account: Account, url: str, address: str, reference: str
) -> httpx.Response:
    await next_lookup_in(timedelta(0))
    return await client.put(
        f"{url}/address",
        json={"address": address, "reference": reference},
        headers=account.headers,
    )


async def reference_to(
    client: httpx.AsyncClient,
    account: Account,
    address: str,
    *,
    number: int = 0,
    search: Search = search_address,
) -> str:
    """The reference of one of the matches a search for the address gives, the first unless told."""

    await next_lookup_in(timedelta(0))
    found = json_object(await search(client, account, address))
    reference: str = found["matches"][number]["reference"]
    return reference


def count_transactions_during_searches(fake_nominatim: FakeNominatim) -> list[int]:
    """A list that gets how many transactions are open during each search from now on."""

    open_transactions: list[int] = []

    async def count_open_transactions() -> None:
        async with AsyncSessionLocal() as db:
            counted = await db.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                    " AND xact_start IS NOT NULL AND pid <> pg_backend_pid()"
                    " AND backend_type = 'client backend'"
                )
            )
            open_transactions.append(counted.scalar_one())

    fake_nominatim.during_searches = count_open_transactions
    return open_transactions
