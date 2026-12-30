import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.host_data import EventDrafts
from tests.support.accounts import Account
from tests.support.address_search import pick_address, reference_to
from tests.support.fake_nominatim import CONVENTION_CENTER_ADDRESS
from tests.support.hosted_events import hosted_events
from tests.support.information_pages import LAN_PAGE
from tests.support.responses import json_list, json_object

# Complete but for their hostProfile.
LISTED: dict[str, Any] = {
    "hosting": "listed",
    "name": "Friday Cup",
    "startsAt": "2030-01-05T03:00:00Z",
    "externalUrl": "https://example.gg/friday-cup",
    "entryFeeCents": 0,
}
LISTED_TOURNAMENT: dict[str, Any] = LISTED | {
    "eventType": "tournament",
    "game": "call_of_duty",
    "gameTitle": "black_ops_7",
    "teamSize": "3v3",
    "bestOf": 5,
    "regions": ["NA", "EU"],
    "skills": ["Amateur"],
}
LISTED_CONVENTION: dict[str, Any] = LISTED | {
    "eventType": "convention",
    "address": CONVENTION_CENTER_ADDRESS,
    "endDate": "2030-01-06",
}
LISTED_LAN: dict[str, Any] = LISTED_CONVENTION | {
    "eventType": "lan",
    "game": "halo",
    "teamSize": "4v4",
}
HOSTED_LAN: dict[str, Any] = {
    "hosting": "hosted",
    "name": "Friday Cup",
    "eventType": "lan",
    "game": "halo",
    "gameTitle": "halo_3",
    "format": "single_elim",
    "teamSize": "4v4",
    "bestOf": 3,
    "address": CONVENTION_CENTER_ADDRESS,
    "startsAt": "2030-01-01T18:00:00Z",
    "entryFeeCents": 0,
}

LAN_KINDS = pytest.mark.parametrize(
    "form",
    [LISTED_LAN, LISTED_CONVENTION, HOSTED_LAN],
    ids=["listed LAN", "convention", "hosted LAN"],
)


def without_address(form: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in form.items() if key != "address"}


async def start_draft(client: httpx.AsyncClient, host: Account, **form: Any) -> str:
    """
    The new draft's id. If the form has an address, its first match is picked, as a LAN can't be
    published without one.
    """

    started = await client.post("/event-drafts", json=form, headers=host.headers)
    draft_id: str = json_object(started, 201)["id"]
    if address := form.get("address", "").strip():
        await pick_first_match(client, host, draft_id, address)
    return draft_id


async def draft_of(client: httpx.AsyncClient, host: Account, form: dict[str, Any]) -> str:
    """start_draft, for the host's own profile. The new draft's id."""

    return await start_draft(client, host, **form, hostProfile=host.profile_public_id)


async def pick_first_match(
    client: httpx.AsyncClient, host: Account, draft_id: str, address: str
) -> None:
    reference = await reference_to(client, host, address)
    json_object(await pick_address(client, host, draft_id, address, reference))


async def start_outdated_draft(host: Account, form: dict[str, Any]) -> str:
    """A draft from before the form's limits changed, so the app wouldn't save it now."""

    async with AsyncSessionLocal.begin() as db:
        draft = EventDrafts(user_id=host.id, form=form)
        db.add(draft)
    return str(draft.id)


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


async def check_draft(client: httpx.AsyncClient, host: Account, draft_id: str) -> httpx.Response:
    return await client.get(f"/event-drafts/{draft_id}/problems", headers=host.headers)


async def draft_problems(client: httpx.AsyncClient, host: Account, draft_id: str) -> dict[str, Any]:
    """What stops the draft from being published: its `errors` by field, and other `refusals`."""

    return json_object(await check_draft(client, host, draft_id))


async def publish_draft(client: httpx.AsyncClient, host: Account, draft_id: str) -> httpx.Response:
    return await client.post(f"/event-drafts/{draft_id}/publish", headers=host.headers)


async def publish(client: httpx.AsyncClient, host: Account, draft_id: str) -> dict[str, Any]:
    """publish_draft, for a draft that nothing is wrong with. The new event's id and path."""

    return json_object(await publish_draft(client, host, draft_id))


async def published(client: httpx.AsyncClient, host: Account, form: dict[str, Any]) -> str:
    """The id of a new event with these details, posted from the host's own profile."""

    draft_id = await draft_of(client, host, form)
    await publish(client, host, draft_id)
    return draft_id


async def public_pages_with(client: httpx.AsyncClient, host: Account, *texts: str) -> list[str]:
    """Which public pages that can show the host's LAN have any of these texts, in any case."""

    pages = [
        LAN_PAGE,
        "/events/lans/Halo",
        "/events/lans/Conventions",
        "/events/all_lans",
        "/events/Halo/verified",
        "/events/lans/verified/event/type",
        "/brackets/discover?game=halo&type=lan",
        f"/brackets/profile/{host.profile_public_id}",
        "/sitemap.xml",
        *(f"/brackets/{event['id']}" for event in await hosted_events(client, host)),
    ]
    having = []
    for page in pages:
        shown = await client.get(page)
        assert shown.status_code == 200, page
        if any(text.lower() in shown.text.lower() for text in texts):
            having.append(page)
    return having


async def age_draft(draft_id: str, days: int) -> None:
    """As if the draft was last edited that many days ago."""

    # Added again already backdated, because the database resets the time on any update.
    async with AsyncSessionLocal.begin() as db:
        draft = await db.get_one(EventDrafts, uuid.UUID(draft_id))
        user_id, form = draft.user_id, draft.form
        await db.delete(draft)
        await db.flush()
        db.add(
            EventDrafts(
                id=uuid.UUID(draft_id),
                user_id=user_id,
                form=form,
                updated_at=clock.now() - timedelta(days=days),
            )
        )
