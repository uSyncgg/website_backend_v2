"""Every way a listed event is deleted: by its owner, by staff, and along with its owner."""

from collections.abc import Awaitable, Callable

import httpx
import pytest

from tests.support.accounts import Account, add_player_profile, create_staff
from tests.support.passes import Lan
from tests.support.responses import json_object
from tests.support.whole_events import cancel, delete

type End = Callable[[httpx.AsyncClient, Account, Lan], Awaitable[httpx.Response]]


async def cancel_then_delete(client: httpx.AsyncClient, host: Account, lan: Lan) -> httpx.Response:
    json_object(await cancel(client, lan.event_id, host))
    return await delete(client, lan.event_id, host)


async def staff_delete(client: httpx.AsyncClient, host: Account, lan: Lan) -> httpx.Response:
    return await delete(client, lan.event_id, await create_staff())


async def leave(client: httpx.AsyncClient, host: Account) -> httpx.Response:
    return await client.delete("/users/me", headers=host.headers)


async def delete_host_profile(client: httpx.AsyncClient, host: Account) -> httpx.Response:
    await add_player_profile(host)
    return await client.delete("/users/me/profiles/host", headers=host.headers)


async def cancel_then_leave(client: httpx.AsyncClient, host: Account, lan: Lan) -> httpx.Response:
    json_object(await cancel(client, lan.event_id, host))
    return await leave(client, host)


async def cancel_then_delete_profile(
    client: httpx.AsyncClient, host: Account, lan: Lan
) -> httpx.Response:
    json_object(await cancel(client, lan.event_id, host))
    return await delete_host_profile(client, host)


every_ending = pytest.mark.parametrize(
    "end",
    [cancel_then_delete, staff_delete, cancel_then_leave, cancel_then_delete_profile],
    ids=["by its owner", "by staff", "with the account", "with the host profile"],
)
