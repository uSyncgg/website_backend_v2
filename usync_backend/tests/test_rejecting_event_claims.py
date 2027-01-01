import asyncio

import httpx
import pytest
from sqlalchemy import select

from app.core import clock
from app.models.host_data import Events
from tests.support.accounts import Account, create_account, create_staff, make_staff
from tests.support.audit_log import logged_details, staff_actions_logged
from tests.support.claim_review import (
    EVERY_LISTING,
    LAN,
    LEAGUE_PARENT,
    WAGER,
    ClaimableKind,
    approve,
    approved,
    change_event,
    claim_in,
    emails_to,
    filed_claim,
    new_claim,
    reject,
    rejected,
)
from tests.support.event_claims import claim_page, file_claim
from tests.support.fake_resend import FakeResend
from tests.support.fake_supabase import FakeSupabase
from tests.support.locks import requests_waiting, rows_held
from tests.support.notifications import notifications
from tests.support.responses import assert_refused

# uSync staff rejecting an Event Claim, and its host filing again. Who may reject is also in
# test_event_permissions, and claims on events that go away in test_claims_on_events_that_go.

REASON = "The picture doesn't show your name."
OWN_CLAIM = "This is your own claim. Ask another staff member to review it."
REVIEWED = "This claim has already been reviewed."


@pytest.fixture(autouse=True)
def outside(storage: FakeSupabase, fake_resend: FakeResend) -> None:
    """Every claim has a picture, and uSync is emailed about it."""


# ---- rejecting ---------------------------------------------------------------------------


@pytest.mark.parametrize("listing", EVERY_LISTING, ids=lambda listing: listing.kind)
async def test_the_host_is_told_why_in_the_app_and_by_email(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend, listing: ClaimableKind
):
    event_id = await listing.create(client)
    claim_id, host = await new_claim(client, event_id)
    other_claim, other_host = await new_claim(client, event_id)

    await rejected(client, claim_id, staff, reason=f"  {REASON} ")

    told = await notifications(client, host)
    assert told == {
        "event_claim_rejected": {
            "event_id": str(event_id),
            "event_name": "Frag Fest",
            "event_path": listing.path,
            "reason": REASON,
        }
    }
    [email] = emails_to(fake_resend, host)
    assert email["subject"] == "Your claim for Frag Fest wasn't approved"
    assert "The picture doesn&#x27;t show your name." in email["html"]
    for private in (staff.email, staff.username):
        assert private not in f"{told}{email}"
    shown = await claim_in(client, staff, claim_id, "reviewed")
    assert (shown["status"], shown["reasonForHost"], shown["staffNote"]) == (
        "rejected",
        REASON,
        None,
    )
    assert shown["reviewedAt"] is not None
    # Only that claim: nobody owns the listing, so the other can still be approved.
    assert (await claim_in(client, staff, other_claim))["status"] == "pending"
    assert await notifications(client, other_host) == {}


async def test_rejecting_is_audit_logged_with_the_reason(client: httpx.AsyncClient, staff: Account):
    event_id = await LAN.create(client)
    claim_id, host = await new_claim(client, event_id)

    await rejected(client, claim_id, staff)

    assert await logged_details("event_claim_reject", staff) == {
        "claim_id": claim_id,
        "event_id": str(event_id),
        "event_name": "Frag Fest",
        "account_id": str(host.id),
        "reason": REASON,
    }


@pytest.mark.parametrize("reason", ["", "   ", "x" * 2001], ids=["empty", "blank", "too long"])
async def test_rejecting_needs_a_reason(client: httpx.AsyncClient, staff: Account, reason: str):
    claim_id, host = await new_claim(client, await LAN.create(client))

    refused = await reject(client, claim_id, staff, reason=reason)

    assert refused.status_code == 422, refused.text
    assert (await claim_in(client, staff, claim_id))["status"] == "pending"
    assert await notifications(client, host) == {}


async def test_a_reviewed_claim_cant_be_reviewed_again(client: httpx.AsyncClient, staff: Account):
    event_id = await LAN.create(client)
    turned_down, _ = await new_claim(client, event_id)
    await rejected(client, turned_down, staff)
    won, _ = await new_claim(client, event_id)
    await approved(client, won, staff)

    for claim_id in (turned_down, won):
        assert_refused(await reject(client, claim_id, staff), 409, REVIEWED)
        assert_refused(await approve(client, claim_id, staff), 409, REVIEWED)
    assert len(await staff_actions_logged("event_claim_reject")) == 1
    assert (await claim_in(client, staff, won, "reviewed"))["status"] == "approved"


@pytest.mark.parametrize("listing", [LAN, WAGER], ids=lambda listing: listing.kind)
async def test_staff_cant_reject_their_own_claim(
    client: httpx.AsyncClient, staff: Account, listing: ClaimableKind
):
    claim_id, host = await new_claim(client, await listing.create(client))
    await make_staff(host)

    assert (await claim_in(client, host, claim_id))["cantRejectReason"] == OWN_CLAIM
    assert_refused(await reject(client, claim_id, host), 403, OWN_CLAIM)

    assert (await claim_in(client, staff, claim_id))["cantRejectReason"] is None
    await rejected(client, claim_id, staff)


@pytest.mark.parametrize("state", ["owned", "cancelled"])
async def test_a_claim_that_cant_be_approved_any_more_can_be_rejected(
    client: httpx.AsyncClient, staff: Account, state: str
):
    event_id = await LAN.create(client)
    claim_id, _ = await new_claim(client, event_id)
    if state == "owned":
        await change_event(event_id, user_id=(await create_account("host")).id)
    else:
        await change_event(event_id, cancelled_at=clock.now(), cancel_reason="admin")

    shown = await claim_in(client, staff, claim_id)
    assert shown["cantApproveReason"] is not None
    assert shown["cantRejectReason"] is None
    await rejected(client, claim_id, staff)


async def test_two_staff_reviewing_a_claim_at_once_only_count_once(
    client: httpx.AsyncClient, staff: Account
):
    event_id = await LAN.create(client)
    claim_id, host = await new_claim(client, event_id)
    other_staff = await create_staff()

    async with rows_held(select(Events).where(Events.id == event_id)):
        approving = asyncio.create_task(approve(client, claim_id, staff))
        rejecting = asyncio.create_task(reject(client, claim_id, other_staff))
        await requests_waiting(2)
    statuses = ((await approving).status_code, (await rejecting).status_code)

    assert sorted(statuses) == [204, 409]
    was_approved = statuses[0] == 204
    assert set(await notifications(client, host)) == {
        "event_claim_approved" if was_approved else "event_claim_rejected"
    }
    assert (await claim_page(client, event_id, host))["owned"] is was_approved


# ---- filing again ------------------------------------------------------------------------


@pytest.mark.parametrize("listing", [LAN, LEAGUE_PARENT], ids=lambda listing: listing.kind)
async def test_the_claim_page_gives_the_last_rejection_until_the_host_files_again(
    client: httpx.AsyncClient, staff: Account, listing: ClaimableKind
):
    event_id = await listing.create(client)
    first, host = await new_claim(client, event_id)
    assert (await claim_page(client, event_id, host))["last_refusal"] is None
    await rejected(client, first, staff, reason="The picture is blurry.")
    await rejected(client, await filed_claim(client, event_id, host), staff)

    page = await claim_page(client, event_id, host)

    assert page["last_refusal"] == {"status": "rejected", "reason": REASON}
    assert (page["owned"], page["pending_claim"]) == (False, False)
    # It's only for the host who was turned down.
    assert (await claim_page(client, event_id, await create_account("host")))[
        "last_refusal"
    ] is None

    await filed_claim(client, event_id, host)
    waiting = await claim_page(client, event_id, host)
    assert (waiting["pending_claim"], waiting["last_refusal"]) == (True, None)


async def test_a_host_who_files_again_can_be_approved(client: httpx.AsyncClient, staff: Account):
    event_id = await LAN.create(client)
    first, host = await new_claim(client, event_id)
    await rejected(client, first, staff)

    await approved(client, await filed_claim(client, event_id, host), staff)

    page = await claim_page(client, event_id, host)
    assert (page["owned"], page["last_refusal"]) == (True, None)


async def test_a_host_whose_claim_lost_sees_why_and_that_the_listing_has_an_owner(
    client: httpx.AsyncClient, staff: Account
):
    event_id = await LAN.create(client)
    won, _ = await new_claim(client, event_id)
    _, lost_host = await new_claim(client, event_id)
    await approved(client, won, staff)

    page = await claim_page(client, event_id, lost_host)

    assert page["owned"] is True
    assert page["last_refusal"]["reason"].startswith("Another host's claim was approved.")
    assert_refused(
        await file_claim(client, event_id, lost_host),
        409,
        "This event already has an owner on uSync.",
    )
