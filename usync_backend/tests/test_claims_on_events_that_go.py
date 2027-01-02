import asyncio
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core import clock
from app.models.host_data import Events
from tests.support.accounts import Account, create_account
from tests.support.claim_review import (
    LAN,
    LEAGUE,
    LEAGUE_PARENT,
    TOURNAMENT,
    ClaimableKind,
    claim_in,
    claims_page,
    emails_to,
    new_claim,
    rejected,
    store_claim,
)
from tests.support.converting import conversion_form, convert, listed_tournament
from tests.support.event_claims import claim_page, file_claim
from tests.support.event_endings import End, every_ending
from tests.support.fake_resend import FakeResend
from tests.support.fake_supabase import FakeSupabase
from tests.support.league_parents import delete_league_parent
from tests.support.listed_brackets import create_bracket
from tests.support.locks import requests_waiting, rows_held
from tests.support.notifications import notifications
from tests.support.passes import Lan, add_tier
from tests.support.responses import assert_refused, json_object
from tests.support.whole_events import DAY, cancel, delete, lan_starting, staff_cancel

# The Event Claims waiting on something that's cancelled or deleted: their hosts aren't left waiting.

CANCELLED = "This event was cancelled, so it can't be claimed."
DELETED = "This listing was deleted from uSync, so it can't be claimed."


@pytest.fixture(autouse=True)
def outside(storage: FakeSupabase, fake_resend: FakeResend) -> None:
    """Every claim has a picture, and uSync is emailed about it."""


async def assert_told(
    client: httpx.AsyncClient,
    fake_resend: FakeResend,
    host: Account,
    event_id: object,
    reason: str,
    *,
    path: str | None,
) -> None:
    """The host was told once, in the app and by email. ::param path None if nothing links to it"""

    about: dict[str, Any] = {"event_id": str(event_id), "event_name": "Frag Fest", "reason": reason}
    if path is not None:
        about["event_path"] = path
    assert await notifications(client, host) == {"event_claim_rejected": about}
    [email] = emails_to(fake_resend, host)
    assert email["subject"] == "Your claim for Frag Fest wasn't approved"
    assert reason.replace("'", "&#x27;") in email["html"]
    assert ("/lans/frag-fest" in email["html"]) is (path == "/lans/frag-fest")


async def bracket_of(client: httpx.AsyncClient, staff: Account, lan: Lan) -> str:
    """The public id of the bracket staff build for a LAN that starts in a DAY."""

    await add_tier(lan, tier_name="Team", requires_team=True, team_size=4)
    starts_at = (clock.now() + DAY).isoformat()
    created = json_object(await create_bracket(client, staff, lan, starts_at=starts_at), 201)
    public_id: str = created["public_id"]
    return public_id


# ---- cancelling --------------------------------------------------------------------------


@dataclass(frozen=True)
class WaysToCancel:
    by_staff: bool
    by_bracket: bool = False


@pytest.mark.parametrize(
    "way",
    [
        WaysToCancel(by_staff=False),
        WaysToCancel(by_staff=True),
        WaysToCancel(by_staff=True, by_bracket=True),
    ],
    ids=["owner", "staff", "staff by its bracket"],
)
async def test_cancelling_an_event_rejects_its_waiting_claims(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend, way: WaysToCancel
):
    owner = await create_account("host")
    lan = await lan_starting(DAY, owner=owner, name="Frag Fest", path="/frag-fest")
    named = lan.event_id
    if way.by_bracket:
        named = await bracket_of(client, staff, lan)
    # Left waiting by an approval from before the site had them.
    hosts = [await create_account("host"), await create_account("host")]
    claims = [str(await store_claim(lan.event_id, host)) for host in hosts]

    json_object(
        await staff_cancel(client, named, staff, reason="Private remark")
        if way.by_staff
        else await cancel(client, named, owner)
    )

    event_id = named if way.by_bracket else lan.event_id
    for claim_id, host in zip(claims, hosts, strict=True):
        shown = await claim_in(client, staff, claim_id, "reviewed")
        assert (shown["status"], shown["reasonForHost"]) == ("rejected", CANCELLED)
        await assert_told(client, fake_resend, host, event_id, CANCELLED, path="/lans/frag-fest")
        page = await claim_page(client, lan.event_id, host)
        assert (page["cancelled"], page["last_refusal"]["reason"]) == (True, CANCELLED)


@pytest.mark.parametrize("listing", [LEAGUE, TOURNAMENT], ids=lambda listing: listing.kind)
async def test_staff_cancelling_any_other_event_does_too(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend, listing: ClaimableKind
):
    event_id = await listing.create(client)
    _, host = await new_claim(client, event_id)
    assert (await claim_page(client, event_id, host))["cancelled"] is False

    json_object(await staff_cancel(client, event_id, staff))

    await assert_told(client, fake_resend, host, event_id, CANCELLED, path=listing.path)


async def test_a_claim_reviewed_before_the_cancel_keeps_its_own_reason(
    client: httpx.AsyncClient, staff: Account
):
    event_id = await LAN.create(client)
    claim_id, host = await new_claim(client, event_id)
    await rejected(client, claim_id, staff, reason="The picture is blurry.")

    json_object(await staff_cancel(client, event_id, staff))

    told = await notifications(client, host)
    assert told["event_claim_rejected"]["reason"] == "The picture is blurry."
    shown = await claim_in(client, staff, claim_id, "reviewed")
    assert shown["reasonForHost"] == "The picture is blurry."


async def test_a_cancel_stands_if_the_emails_fail(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend
):
    event_id = await LAN.create(client)
    _, host = await new_claim(client, event_id)
    fake_resend.down = True

    json_object(await staff_cancel(client, event_id, staff))

    assert "event_claim_rejected" in await notifications(client, host)


async def test_a_claim_filed_while_the_event_is_being_cancelled_isnt_left_waiting(
    client: httpx.AsyncClient, staff: Account
):
    event_id, host = await LAN.create(client), await create_account("host")

    async with rows_held(select(Events).where(Events.id == event_id)):
        cancelling = asyncio.create_task(staff_cancel(client, event_id, staff))
        await requests_waiting(1)
        filing = asyncio.create_task(file_claim(client, event_id, host))
        await requests_waiting(2)
    json_object(await cancelling)

    assert_refused(await filing, 409, CANCELLED)
    assert (await claims_page(client, staff))["listings"] == []


# ---- converting to hosted ------------------------------------------------------------------


HOSTED = "uSync hosts this event now, so it can't be claimed."


async def test_converting_an_event_rejects_its_waiting_claims(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend
):
    owner, host = await create_account("host"), await create_account("host")
    event_id = await listed_tournament(client, owner, name="Frag Fest")
    # Left waiting by an owner set by hand.
    claim_id = str(await store_claim(uuid.UUID(event_id), host))

    converted = json_object(await convert(client, event_id, owner, conversion_form(owner)))

    shown = await claim_in(client, staff, claim_id, "reviewed")
    assert (shown["status"], shown["reasonForHost"]) == ("rejected", HOSTED)
    told = (await notifications(client, host))["event_claim_rejected"]
    assert (told["event_path"], told["reason"]) == (f"/tournaments{converted['path']}", HOSTED)
    [email] = emails_to(fake_resend, host)
    assert email["subject"] == "Your claim for Frag Fest wasn't approved"


async def test_claims_keep_waiting_if_the_conversion_is_refused(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend
):
    owner, host = await create_account("host"), await create_account("host")
    event_id = await listed_tournament(client, owner)
    claim_id = str(await store_claim(uuid.UUID(event_id), host))

    refused = await convert(client, event_id, owner, conversion_form(owner, bestOf=2))

    assert refused.status_code == 422, refused.text
    assert (await claim_in(client, staff, claim_id))["status"] == "pending"
    assert emails_to(fake_resend, host) == []


# ---- deleting ----------------------------------------------------------------------------


@every_ending
async def test_every_way_an_event_is_deleted_tells_the_hosts_waiting_on_it(
    client: httpx.AsyncClient, fake_resend: FakeResend, end: End
):
    owner, host = await create_account("host"), await create_account("host")
    lan = await lan_starting(DAY, host=owner, name="Frag Fest", path="/frag-fest")
    # Cancelled first, or its owner doing that would reject the claim before the delete.
    json_object(await cancel(client, lan.event_id, owner))
    await store_claim(lan.event_id, host)

    gone = await end(client, owner, lan)

    assert gone.is_success, gone.text
    await assert_told(client, fake_resend, host, lan.event_id, DELETED, path=None)


@every_ending
async def test_deleting_a_lan_with_a_bracket_tells_them_too(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend, end: End
):
    owner, host = await create_account("host"), await create_account("host")
    lan = await lan_starting(DAY, host=owner, name="Frag Fest", path="/frag-fest")
    public_id = await bracket_of(client, staff, lan)
    json_object(await cancel(client, lan.event_id, owner))
    await store_claim(lan.event_id, host)

    gone = await end(client, owner, lan)

    assert gone.is_success, gone.text
    await assert_told(client, fake_resend, host, public_id, DELETED, path=None)


async def test_deleting_only_a_lans_bracket_keeps_its_claims_waiting(
    client: httpx.AsyncClient, staff: Account
):
    owner, host = await create_account("host"), await create_account("host")
    lan = await lan_starting(DAY, owner=owner)
    public_id = await bracket_of(client, staff, lan)
    claim_id = str(await store_claim(lan.event_id, host))

    deleted = await client.delete(f"/brackets/{public_id}", headers=owner.headers)

    assert deleted.status_code == 204, deleted.text
    assert (await claim_in(client, staff, claim_id))["status"] == "pending"
    assert await notifications(client, host) == {}


@pytest.mark.parametrize("listing", [LAN, LEAGUE, TOURNAMENT], ids=lambda listing: listing.kind)
async def test_staff_deleting_an_event_tells_the_hosts_waiting_on_it(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend, listing: ClaimableKind
):
    event_id = await listing.create(client)
    _, host = await new_claim(client, event_id)

    assert (await delete(client, event_id, staff)).status_code == 204

    await assert_told(client, fake_resend, host, event_id, DELETED, path=None)
    for which in ("waiting", "reviewed"):
        assert (await claims_page(client, staff, which))["listings"] == []


async def test_deleting_a_league_parent_tells_the_hosts_waiting_on_it(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend
):
    parent_id = await LEAGUE_PARENT.create(client)
    _, host = await new_claim(client, parent_id)

    assert (await delete_league_parent(client, staff, parent_id)).status_code == 204

    await assert_told(client, fake_resend, host, parent_id, DELETED, path=None)


async def test_an_event_that_stays_when_its_owner_leaves_keeps_its_claims_waiting(
    client: httpx.AsyncClient, staff: Account
):
    owner, host = await create_account("host"), await create_account("host")
    lan = await lan_starting(-3 * DAY, host=owner)
    claim_id = str(await store_claim(lan.event_id, host))

    assert (await client.delete("/users/me", headers=owner.headers)).status_code == 204

    assert (await claim_in(client, staff, claim_id))["status"] == "pending"
    assert await notifications(client, host) == {}
