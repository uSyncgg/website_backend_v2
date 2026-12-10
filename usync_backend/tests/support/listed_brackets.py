from typing import Any

import httpx
from sqlalchemy import update

from app.core.db import AsyncSessionLocal
from app.models.users import Profiles
from tests.support.accounts import Account, create_account
from tests.support.passes import Lan


async def create_usync_host() -> Account:
    """uSync's own host profile, MattRando, which hosts every listed LAN bracket."""

    host = await create_account("host")
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(Profiles)
            .where(Profiles.id == host.profile_id)
            .values(username="MattRando", canonical_username="mattrando")
        )
    return host


async def create_bracket(
    client: httpx.AsyncClient, staff: Account, lan: Lan, **settings: Any
) -> httpx.Response:
    """Staff create the listed LAN's bracket: single elimination, best of 3, unless overridden."""

    body = {
        "format": "single_elim",
        "best_of": 3,
        "final_best_of": None,
        "starts_at": "2030-01-01T18:00:00Z",
    } | settings
    return await client.post(
        f"/admin/passes/events/{lan.event_id}/bracket", json=body, headers=staff.headers
    )


async def list_entrants(client: httpx.AsyncClient, staff: Account, lan: Lan) -> httpx.Response:
    """Staff load the entrant list of the listed LAN's bracket, which reconciles it first."""

    return await client.get(
        f"/admin/passes/events/{lan.event_id}/bracket/entrants", headers=staff.headers
    )
