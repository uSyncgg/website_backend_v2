"""uSync staff reviewing Event Claims, and a listing of each kind to claim."""

import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
import pytest

from app.core.db import AsyncSessionLocal
from app.models.event_claims import EventClaims
from app.models.host_data import Events
from tests.support.accounts import Account, create_account, create_staff
from tests.support.event_claims import CLAIM_FORM, file_claim
from tests.support.fake_resend import FakeResend
from tests.support.listed_brackets import create_bracket
from tests.support.listings import (
    autumn_league,
    create_head_to_head,
    create_league_parent,
    create_wager,
)
from tests.support.passes import Lan, add_team_pass, create_lan
from tests.support.responses import json_object
from tests.support.staff_listings import STAFF_TOURNAMENT, post_listing

CLAIMS = "/admin/event-claims"


async def filed_claim(client: httpx.AsyncClient, event_id: object, host: Account) -> str:
    """The id of a new claim. Needs the `storage` fixture, for its proof picture."""

    claim_id: str = json_object(await file_claim(client, event_id, host), 201)["id"]
    return claim_id


async def new_claim(client: httpx.AsyncClient, event_id: object) -> tuple[str, Account]:
    """filed_claim by a new host. The claim's id, and the host."""

    host = await create_account("host")
    return await filed_claim(client, event_id, host), host


async def store_claim(event_id: uuid.UUID, host: Account) -> uuid.UUID:
    """A waiting claim of the host's on any listing, even one that can't be claimed any more."""

    claim = EventClaims(
        id=uuid.uuid4(),
        event_id=event_id,
        account_id=host.id,
        **CLAIM_FORM,
        proof_path=f"{host.id}/proof.webp",
    )
    async with AsyncSessionLocal.begin() as db:
        db.add(claim)
    return claim.id


async def store_approved_claim(event_id: uuid.UUID, host: Account) -> uuid.UUID:
    """store_claim, approved, so the host owns the listing because of it."""

    claim_id = await store_claim(event_id, host)
    async with AsyncSessionLocal.begin() as db:
        (await db.get_one(EventClaims, claim_id)).status = "approved"
    await change_event(
        event_id, user_id=host.id, host_profile_id=host.profile_id, approved_claim_id=claim_id
    )
    return claim_id


async def backdate_claim(claim_id: str, *, days: int) -> None:
    """Moves when the claim was filed, and reviewed if it was, that much further back."""

    by = timedelta(days=days)
    async with AsyncSessionLocal.begin() as db:
        claim = await db.get_one(EventClaims, uuid.UUID(claim_id))
        claim.created_at -= by
        if claim.reviewed_at is not None:
            claim.reviewed_at -= by


async def approve(
    client: httpx.AsyncClient,
    claim_id: object,
    staff: Account,
    *,
    note: str | None = None,
    included: Sequence[object] | None = None,
    left_out: Sequence[object] = (),
) -> httpx.Response:
    """
    ::param included the divisions to give with their League Parent. None sends no divisions at all
    ::param left_out those it was shown, but leaves out
    """

    body: dict[str, object] = {"staffNote": note}
    if included is not None:
        body["divisions"] = _picked(included, left_out)
    return await client.post(f"{CLAIMS}/{claim_id}/approve", json=body, headers=staff.headers)


async def approved(client: httpx.AsyncClient, claim_id: object, staff: Account) -> None:
    response = await approve(client, claim_id, staff)
    assert response.status_code == 204, response.text


async def claims_page(
    client: httpx.AsyncClient, staff: Account, which: str = "waiting", **params: str | int
) -> dict[str, Any]:
    """One page of a list on the Claims tab. ::param which "waiting" or "reviewed" """

    return json_object(
        await client.get(CLAIMS, params={"list": which, **params}, headers=staff.headers)
    )


async def claim_in(
    client: httpx.AsyncClient, staff: Account, claim_id: str, which: str = "waiting"
) -> dict[str, Any]:
    """The claim as it's on the list's first page."""

    page = await claims_page(client, staff, which)
    [claim] = [
        claim
        for listed in page["listings"]
        for claim in listed["claims"]
        if claim["id"] == claim_id
    ]
    shown: dict[str, Any] = claim
    return shown


async def reject(
    client: httpx.AsyncClient,
    claim_id: object,
    staff: Account,
    *,
    reason: str = "The picture doesn't show your name.",
) -> httpx.Response:
    return await client.post(
        f"{CLAIMS}/{claim_id}/reject", json={"reasonForHost": reason}, headers=staff.headers
    )


async def rejected(
    client: httpx.AsyncClient, claim_id: object, staff: Account, **fields: str
) -> None:
    response = await reject(client, claim_id, staff, **fields)
    assert response.status_code == 204, response.text


async def undo(
    client: httpx.AsyncClient,
    claim_id: object,
    staff: Account,
    *,
    reason: str = "You don't run this event.",
    included: Sequence[object] | None = None,
    left_out: Sequence[object] = (),
) -> httpx.Response:
    """
    Undoes an approved claim. ::param included the divisions to take back with their League Parent, as
    for approve
    """

    body: dict[str, object] = {"reasonForHost": reason}
    if included is not None:
        body["divisions"] = _picked(included, left_out)
    return await client.post(f"{CLAIMS}/{claim_id}/undo", json=body, headers=staff.headers)


async def undone(client: httpx.AsyncClient, claim_id: object, staff: Account) -> None:
    response = await undo(client, claim_id, staff)
    assert response.status_code == 204, response.text


async def to_undo(client: httpx.AsyncClient, claim_id: object, staff: Account) -> httpx.Response:
    """What undoing the claim would take back."""

    return await client.get(f"{CLAIMS}/{claim_id}/undo", headers=staff.headers)


def _picked(included: Sequence[object], left_out: Sequence[object]) -> dict[str, list[str]]:
    return {
        "included": [str(event_id) for event_id in included],
        "leftOut": [str(event_id) for event_id in left_out],
    }


def emails_to(fake_resend: FakeResend, account: Account) -> list[dict[str, Any]]:
    return [email for email in fake_resend.emails if email["to"] == [account.email]]


async def change_event(event_id: object, **columns: object) -> None:
    """Puts an event in a state its claim has to cope with."""

    async with AsyncSessionLocal.begin() as db:
        event = await db.get_one(Events, event_id)
        for column, value in columns.items():
            setattr(event, column, value)


@dataclass(frozen=True)
class ClaimableKind:
    """
    ::param create a listing of this kind called Frag Fest with no owner
    ::param path its page's on the site
    ::param page where the API answers with its page
    """

    kind: str
    create: Callable[..., Awaitable[uuid.UUID | str]]
    path: str
    page: str


async def _lan(client: httpx.AsyncClient, **fields: Any) -> uuid.UUID:
    return (await create_lan(name="Frag Fest", path="/frag-fest", **fields)).event_id


async def _convention(client: httpx.AsyncClient, **fields: Any) -> uuid.UUID:
    return await _lan(client, game="Conventions", **fields)


async def _league(client: httpx.AsyncClient, **fields: Any) -> uuid.UUID:
    return await autumn_league(name="Frag Fest", path="/frag-fest", **fields)


async def _tournament(client: httpx.AsyncClient, **fields: Any) -> str:
    """::param fields only `verified`, as uSync staff post it through the API"""

    form = STAFF_TOURNAMENT | {"name": "Frag Fest"} | fields
    event_id: str = json_object(await post_listing(client, await create_staff(), form), 201)["id"]
    return event_id


async def _wager(client: httpx.AsyncClient, **fields: Any) -> uuid.UUID:
    return await create_wager(name="Frag Fest", path="/frag-fest", **fields)


async def _head_to_head(client: httpx.AsyncClient, **fields: Any) -> uuid.UUID:
    return await create_head_to_head(name="Frag Fest", path="/frag-fest", **fields)


async def _league_parent(client: httpx.AsyncClient, **fields: Any) -> uuid.UUID:
    return await create_league_parent(name="Frag Fest", path="/frag-fest", game="Halo", **fields)


LAN = ClaimableKind("lan", _lan, "/lans/frag-fest", "/events/lans/frag-fest/information")
CONVENTION = ClaimableKind(
    "convention", _convention, "/lans/frag-fest", "/events/lans/frag-fest/information"
)
LEAGUE = ClaimableKind(
    "league",
    _league,
    "/games/halo/leagues/frag-fest",
    "/events/leagues/Halo/frag-fest/information",
)
TOURNAMENT = ClaimableKind(
    "tournament",
    _tournament,
    "/tournaments/frag-fest",
    "/events/tournaments/frag-fest/information",
)
WAGER = ClaimableKind(
    "wager", _wager, "/games/halo/wagers/frag-fest", "/events/wagers/Halo/frag-fest"
)
HEAD_TO_HEAD = ClaimableKind(
    "head-to-head",
    _head_to_head,
    "/games/halo/head-to-head/frag-fest",
    "/events/head-to-head/Halo/frag-fest",
)
LEAGUE_PARENT = ClaimableKind(
    "league_parent",
    _league_parent,
    "/games/halo/leagues/frag-fest",
    "/events/leagues/Halo/frag-fest/information",
)
# What one claim covers alone: a League Parent's divisions come with it.
_SINGLE = (LAN, CONVENTION, LEAGUE, TOURNAMENT, WAGER, HEAD_TO_HEAD)
EVERY_LISTING = (*_SINGLE, LEAGUE_PARENT)
single_listings = pytest.mark.parametrize("listing", _SINGLE, ids=lambda listing: listing.kind)


# Refuses a review of a League Parent's claim that was shown other divisions.
DIVISIONS_CHANGED = (
    "This league's divisions have changed since you opened the claim. Check them again."
)


async def unowned_parent(client: httpx.AsyncClient) -> uuid.UUID:
    """A League Parent called Frag Fest."""

    return uuid.UUID(str(await LEAGUE_PARENT.create(client)))


async def division(name: str, **fields: Any) -> uuid.UUID:
    """A Halo league under unowned_parent's League Parent, with no owner unless given one."""

    return await autumn_league(name=name, path=f"/{name.lower()}", group="Frag Fest", **fields)


async def lan_with_bracket(client: httpx.AsyncClient, staff: Account) -> tuple[uuid.UUID, str]:
    """A listed LAN nobody owns. Its id, and its bracket's public id."""

    event_id = uuid.UUID(str(await LAN.create(client)))
    lan = Lan(event_id, "frag-fest")
    await add_team_pass(lan)
    public_id: str = json_object(await create_bracket(client, staff, lan), 201)["public_id"]
    return event_id, public_id
