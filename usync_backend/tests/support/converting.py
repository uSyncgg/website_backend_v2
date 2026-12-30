"""A host's listed tournament, and converting it to hosted."""

import uuid
from typing import Any

import httpx

from app.core.db import AsyncSessionLocal
from app.models.host_data import Events
from tests.support.accounts import Account
from tests.support.event_drafts import LISTED_TOURNAMENT, publish_draft, start_draft
from tests.support.responses import json_object
from tests.support.tournaments import CALL_OF_DUTY

# The game itself comes from the listing.
HOSTED_CALL_OF_DUTY = {key: value for key, value in CALL_OF_DUTY.items() if key != "game"}


async def listed_tournament(client: httpx.AsyncClient, host: Account, **fields: Any) -> str:
    """The id of a free Call of Duty tournament at /friday-cup, unless told otherwise."""

    form = LISTED_TOURNAMENT | {"hostProfile": host.profile_public_id} | fields
    draft_id = await start_draft(client, host, **form)
    return json_object(await publish_draft(client, host, draft_id))["id"]


def conversion_form(host: Account, **fields: Any) -> dict[str, Any]:
    """Everything a Call of Duty event needs to be hosted, or another game's with its gameTitle."""

    game = {} if "gameTitle" in fields else HOSTED_CALL_OF_DUTY
    return {
        "hostProfile": host.profile_public_id,
        "teamSize": "2v2",
        "format": "single_elim",
        "bestOf": 3,
        **game,
    } | fields


async def convert(
    client: httpx.AsyncClient, event_id: object, account: Account, form: dict[str, Any]
) -> httpx.Response:
    return await client.post(f"/events/{event_id}/convert", json=form, headers=account.headers)


async def show_images(event_id: str) -> None:
    """Gives the event a header and banner image, as uSync staff do."""

    async with AsyncSessionLocal.begin() as db:
        event = await db.get_one(Events, uuid.UUID(event_id))
        event.header_img, event.banner_img = "header.webp", "banner.webp"


async def starting_values(
    client: httpx.AsyncClient, event_id: object, account: Account
) -> httpx.Response:
    return await client.get(f"/events/{event_id}/conversion", headers=account.headers)
