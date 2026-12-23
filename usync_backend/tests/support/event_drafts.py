from typing import Any

import httpx

from tests.support.accounts import Account
from tests.support.responses import json_list, json_object


async def start_draft(client: httpx.AsyncClient, host: Account, **form: Any) -> str:
    """The new draft's id."""

    started = await client.post("/event-drafts", json=form, headers=host.headers)
    return json_object(started, 201)["id"]


async def saved_form(client: httpx.AsyncClient, host: Account, draft_id: str) -> dict[str, Any]:
    """The draft's form, as its owner finds it on reopening the draft."""

    draft = json_object(await client.get(f"/event-drafts/{draft_id}", headers=host.headers))
    assert draft["id"] == draft_id
    return draft["form"]


async def save(
    client: httpx.AsyncClient, host: Account, draft_id: str, **changes: Any
) -> httpx.Response:
    return await client.patch(f"/event-drafts/{draft_id}", json=changes, headers=host.headers)


async def draft_ids(client: httpx.AsyncClient, host: Account) -> list[str]:
    drafts = json_list(await client.get("/event-drafts", headers=host.headers))
    return [draft["id"] for draft in drafts]


async def publish_draft(client: httpx.AsyncClient, host: Account, draft_id: str) -> httpx.Response:
    return await client.post(f"/event-drafts/{draft_id}/publish", headers=host.headers)
