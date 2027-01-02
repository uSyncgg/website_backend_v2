import asyncio
import uuid
from datetime import date, datetime

import httpx
import pytest
from sqlalchemy import select

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.event_claims import EventClaims
from app.models.host_data import Events
from app.models.users import UsersParent
from tests.support.accounts import (
    Account,
    add_player_profile,
    add_profile,
    create_account,
    create_staff,
    make_staff,
    set_verified,
)
from tests.support.audit_log import logged_details, staff_actions_logged
from tests.support.claim_review import (
    CONVENTION,
    HEAD_TO_HEAD,
    LAN,
    LEAGUE,
    TOURNAMENT,
    WAGER,
    ClaimableKind,
    approve,
    approved,
    change_event,
    claim_in,
    claims_page,
    emails_to,
    lan_with_bracket,
    new_claim,
    single_listings,
    store_claim,
)
from tests.support.converting import conversion_form, convert
from tests.support.event_claims import claim_page, file_claim
from tests.support.event_drafts import LISTED_LAN, draft_of, publish_draft
from tests.support.fake_resend import FakeResend
from tests.support.fake_supabase import FakeSupabase
from tests.support.hosted_events import (
    accept_invite,
    add_event_admin_to,
    admin_invites,
    event_page,
    invite_event_admin,
)
from tests.support.locks import requests_waiting, rows_held
from tests.support.notifications import notifications
from tests.support.own_listings import own_listed
from tests.support.profile_events import profile_events
from tests.support.responses import assert_refused, json_object
from tests.support.whole_events import DAY

# uSync staff approving an Event Claim. What the Claims tab shows is in test_claims_tab, and who may
# approve also in test_event_permissions.

LOST = (
    "Another host's claim was approved. If you think that's a mistake, contact us at "
    "contact@usync.gg."
)


@pytest.fixture(autouse=True)
def outside(storage: FakeSupabase, fake_resend: FakeResend) -> None:
    """Every claim has a picture, and uSync is emailed about it."""


def over() -> dict[str, datetime | date]:
    """The dates of an event that has finished."""

    return {"starts_at": clock.now() - 400 * DAY, "end_date": (clock.now() - 399 * DAY).date()}


# ---- approving ---------------------------------------------------------------------------


@single_listings
async def test_approving_a_claim_makes_the_host_its_owner_and_its_host(
    client: httpx.AsyncClient, staff: Account, listing: ClaimableKind
):
    event_id = await listing.create(client)
    claim_id, host = await new_claim(client, event_id)
    await set_verified(host)
    assert json_object(await client.get(listing.page))["verified"] is False

    await approved(client, claim_id, staff)

    assert (await claim_page(client, event_id, await create_account("host")))["owned"] is True
    # It goes by its host's verification now.
    assert json_object(await client.get(listing.page))["verified"] is True


@pytest.mark.parametrize(
    "listing", [LAN, CONVENTION, LEAGUE, TOURNAMENT], ids=lambda listing: listing.kind
)
async def test_an_approved_event_is_on_the_hosts_dashboard_and_profile(
    client: httpx.AsyncClient, staff: Account, listing: ClaimableKind
):
    event_id = await listing.create(client)
    claim_id, host = await new_claim(client, event_id)

    await approved(client, claim_id, staff)

    assert [event["id"] for event in await own_listed(client, host)] == [str(event_id)]
    shown = await profile_events(client, host.profile_public_id)
    assert [event["id"] for event in shown] == [str(event_id)]


@pytest.mark.parametrize(
    ("listing", "verified_list"),
    [
        (LAN, "/events/Halo/verified"),
        (CONVENTION, "/events/lans/verified/event/type"),
        (LEAGUE, "/events/Halo/verified"),
        (WAGER, "/events/Halo/verified"),
        (HEAD_TO_HEAD, "/events/Halo/verified"),
    ],
    ids=lambda value: value.kind if isinstance(value, ClaimableKind) else "",
)
async def test_the_cached_verified_lists_follow_an_approval_at_once(
    client: httpx.AsyncClient, staff: Account, listing: ClaimableKind, verified_list: str
):
    event_id = await listing.create(client, verified=True)
    claim_id, _ = await new_claim(client, event_id)
    assert str(event_id) in (await client.get(verified_list)).text

    await approved(client, claim_id, staff)

    # Its host isn't verified.
    assert str(event_id) not in (await client.get(verified_list)).text


async def test_a_past_event_can_be_approved(client: httpx.AsyncClient, staff: Account):
    event_id = await LAN.create(client)
    await change_event(event_id, **over())
    claim_id, host = await new_claim(client, event_id)

    await approved(client, claim_id, staff)

    assert [event["id"] for event in await own_listed(client, host)] == [str(event_id)]


async def test_approving_is_audit_logged_with_the_staff_note(
    client: httpx.AsyncClient, staff: Account
):
    event_id = await LAN.create(client)
    claim_id, host = await new_claim(client, event_id)

    response = await approve(client, claim_id, staff, note="  Matches their site.  ")

    assert response.status_code == 204, response.text
    assert await logged_details("event_claim_approve", staff) == {
        "claim_id": claim_id,
        "event_id": str(event_id),
        "event_name": "Frag Fest",
        "account_id": str(host.id),
        "note": "Matches their site.",
    }


async def test_an_account_at_the_event_limit_can_be_approved_and_claimed_events_count(
    client: httpx.AsyncClient, staff: Account, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("app.services.event_limit.MAX_EVENTS_PER_ACCOUNT", 1)
    event_id, host = await LAN.create(client), await create_account("host")
    posted = await publish_draft(client, host, await draft_of(client, host, LISTED_LAN))
    json_object(posted)
    claim_id = json_object(await file_claim(client, event_id, host), 201)["id"]

    await approved(client, claim_id, staff)

    assert len(await own_listed(client, host)) == 2
    claimed_only, claimant = await new_claim(client, await LEAGUE.create(client))
    await approved(client, claimed_only, staff)
    assert_refused(
        await publish_draft(client, claimant, await draft_of(client, claimant, LISTED_LAN)),
        409,
        "An account can have up to 1 published events.",
    )


# ---- telling the hosts -------------------------------------------------------------------


@single_listings
async def test_the_approved_host_is_told_in_the_app_and_by_email(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend, listing: ClaimableKind
):
    event_id = await listing.create(client)
    claim_id, host = await new_claim(client, event_id)

    assert (await approve(client, claim_id, staff, note="Seems shady")).status_code == 204

    only_usync_changes_it = listing in (WAGER, HEAD_TO_HEAD)
    told = await notifications(client, host)
    assert told == {
        "event_claim_approved": {
            "event_id": str(event_id),
            "event_name": "Frag Fest",
            "event_path": listing.path,
            "contact_to_change": only_usync_changes_it,
        }
    }
    [email] = emails_to(fake_resend, host)
    assert email["subject"] == "You now own Frag Fest on uSync"
    assert f'href="https://www.usync.gg{listing.path}"' in email["html"]
    assert ("To change its details, contact us" in email["html"]) is only_usync_changes_it
    for private in ("Seems shady", staff.email, staff.username):
        assert private not in f"{told}{email}"


async def test_the_other_claims_on_the_listing_are_rejected_and_their_hosts_told(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend
):
    event_id, other_event = await LAN.create(client), await WAGER.create(client)
    claim_id, host = await new_claim(client, event_id)
    lost_id, lost_host = await new_claim(client, event_id)
    elsewhere = json_object(await file_claim(client, other_event, lost_host), 201)["id"]

    assert (await approve(client, claim_id, staff, note="Seems shady")).status_code == 204

    lost = await claim_in(client, staff, lost_id, "reviewed")
    assert (lost["status"], lost["reasonForHost"], lost["staffNote"]) == ("rejected", LOST, None)
    told = await notifications(client, lost_host)
    assert told == {
        "event_claim_rejected": {
            "event_id": str(event_id),
            "event_name": "Frag Fest",
            "event_path": "/lans/frag-fest",
            "reason": LOST,
        }
    }
    [email] = emails_to(fake_resend, lost_host)
    assert email["subject"] == "Your claim for Frag Fest wasn't approved"
    assert "contact@usync.gg" in email["html"]
    for private in ("Seems shady", staff.email, staff.username, host.email, host.username):
        assert private not in f"{told}{email}"
    # Their claim on something else still waits.
    assert (await claim_in(client, staff, elsewhere))["status"] == "pending"


@pytest.mark.parametrize("accepts", [True, False], ids=["event admin", "invited"])
async def test_a_host_who_helped_run_its_bracket_is_only_its_owner_from_then_on(
    client: httpx.AsyncClient, staff: Account, accepts: bool
):
    # Only staff with money access can invite someone to a bracket nobody owns.
    inviter = await create_staff(can_manage_money=True)
    event_id, public_id = await lan_with_bracket(client, staff)
    other_admin = await add_event_admin_to(client, public_id, inviter)
    claim_id, host = await new_claim(client, event_id)
    json_object(
        await invite_event_admin(client, public_id, inviter, await add_player_profile(host))
    )
    [invite] = await admin_invites(client, host)
    if accepts:
        assert (await accept_invite(client, host, invite["id"])).is_success

    await approved(client, claim_id, staff)

    page = await event_page(client, public_id, host)
    assert [admin["username"] for admin in page["admins"]] == [other_admin.username]
    assert (page["isEventOwner"], page["canManage"]) == (True, True)
    assert await admin_invites(client, host) == []


async def test_an_approval_stands_if_its_emails_fail(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend
):
    event_id = await LAN.create(client)
    claim_id, host = await new_claim(client, event_id)
    _, lost_host = await new_claim(client, event_id)
    fake_resend.down = True

    await approved(client, claim_id, staff)

    # One failing doesn't stop the next.
    refused_to = [email["to"] for email in fake_resend.refused_emails]
    assert [host.email] in refused_to
    assert [lost_host.email] in refused_to
    assert (await claim_page(client, event_id, host))["owned"] is True
    assert "event_claim_approved" in await notifications(client, host)


async def test_a_listings_name_cant_add_markup_to_an_email(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend
):
    event_id = await LAN.create(client)
    await change_event(event_id, name="<b>Frag</b>")
    claim_id, host = await new_claim(client, event_id)

    await approved(client, claim_id, staff)

    [email] = emails_to(fake_resend, host)
    assert "<b>" not in email["html"]


# ---- when it can't be approved -----------------------------------------------------------


async def assert_cant_approve(
    client: httpx.AsyncClient, claim_id: str, staff: Account, status_code: int, reason: str
) -> None:
    """The Claims tab gives the reason, approving is refused with it, and the claim still waits."""

    assert (await claim_in(client, staff, claim_id))["cantApproveReason"] == reason
    assert_refused(await approve(client, claim_id, staff), status_code, reason)
    assert (await claim_in(client, staff, claim_id))["status"] == "pending"


async def test_a_listing_that_has_an_owner_by_now(client: httpx.AsyncClient, staff: Account):
    event_id = await LAN.create(client)
    claim_id, _ = await new_claim(client, event_id)
    await change_event(event_id, user_id=(await create_account("host")).id)

    await assert_cant_approve(
        client, claim_id, staff, 409, "This event already has an owner on uSync."
    )


async def test_a_cancelled_event(client: httpx.AsyncClient, staff: Account):
    event_id = await LAN.create(client)
    claim_id, _ = await new_claim(client, event_id)
    await change_event(event_id, cancelled_at=clock.now(), cancel_reason="admin")

    await assert_cant_approve(
        client, claim_id, staff, 409, "This event was cancelled, so it can't be claimed."
    )


async def test_an_event_that_became_hosted(client: httpx.AsyncClient, staff: Account):
    event_id, owner = await TOURNAMENT.create(client), await create_account("host")
    await change_event(event_id, user_id=owner.id)
    json_object(await convert(client, event_id, owner, conversion_form(owner)))
    # Converting rejects what's waiting, so only one from before it did that still can be.
    claim_id = str(await store_claim(uuid.UUID(str(event_id)), await create_account("host")))

    await assert_cant_approve(
        client, claim_id, staff, 409, "uSync hosts this event now, so it can't be claimed."
    )


async def test_a_claimant_without_a_host_profile_until_they_make_a_new_one(
    client: httpx.AsyncClient, staff: Account
):
    event_id = await LAN.create(client)
    claim_id, host = await new_claim(client, event_id)
    await add_player_profile(host)
    json_object(await client.delete("/users/me/profiles/host", headers=host.headers))

    await assert_cant_approve(
        client,
        claim_id,
        staff,
        409,
        "The claimant has deleted their host profile. You can approve this once they make a new "
        "one.",
    )
    assert (await claim_in(client, staff, claim_id))["hostProfile"] is None

    new_profile = await add_profile(host, "host")
    await approved(client, claim_id, staff)

    shown = await profile_events(client, new_profile.profile_public_id)
    assert [event["id"] for event in shown] == [str(event_id)]


@pytest.mark.parametrize("listing", [LAN, WAGER], ids=lambda listing: listing.kind)
async def test_staff_cant_approve_their_own_claim(
    client: httpx.AsyncClient, staff: Account, listing: ClaimableKind
):
    claim_id, host = await new_claim(client, await listing.create(client))
    await make_staff(host)

    await assert_cant_approve(
        client,
        claim_id,
        host,
        403,
        "This is your own claim. Ask another staff member to review it.",
    )
    await approved(client, claim_id, staff)


async def test_a_reviewed_claim_cant_be_approved_again(client: httpx.AsyncClient, staff: Account):
    event_id = await LAN.create(client)
    claim_id, _ = await new_claim(client, event_id)
    lost_id, _ = await new_claim(client, event_id)
    await approved(client, claim_id, staff)

    for reviewed in (claim_id, lost_id):
        assert_refused(
            await approve(client, reviewed, staff), 409, "This claim has already been reviewed."
        )
    assert len(await staff_actions_logged("event_claim_approve")) == 1


async def test_an_unknown_claim(client: httpx.AsyncClient, staff: Account):
    assert_refused(
        await approve(client, uuid.uuid4(), staff),
        404,
        "This claim is gone. Its account or its listing was deleted.",
    )


# ---- at the same time --------------------------------------------------------------------


async def test_two_staff_approving_different_claims_at_once_give_it_one_owner(
    client: httpx.AsyncClient, staff: Account
):
    event_id = await LAN.create(client)
    claims = [await new_claim(client, event_id), await new_claim(client, event_id)]
    reviewers = [staff, await create_staff()]

    async with rows_held(select(Events).where(Events.id == event_id)):
        approving = [
            asyncio.create_task(approve(client, claim_id, reviewer))
            for (claim_id, _), reviewer in zip(claims, reviewers, strict=True)
        ]
        await requests_waiting(2)
    statuses = [(await each).status_code for each in approving]

    assert sorted(statuses) == [204, 409]
    for (claim_id, host), status in zip(claims, statuses, strict=True):
        won = status == 204
        assert len(await own_listed(client, host)) == int(won)
        reviewed = await claim_in(client, staff, claim_id, "reviewed")
        assert reviewed["status"] == ("approved" if won else "rejected")


@pytest.mark.parametrize("listing", [LAN, WAGER], ids=lambda listing: listing.kind)
@pytest.mark.parametrize("leaving", ["profile", "account"])
@pytest.mark.parametrize("first", ["approve", "leave"])
async def test_a_claimant_leaving_meanwhile_never_leaves_half_an_approval(
    client: httpx.AsyncClient, staff: Account, listing: ClaimableKind, leaving: str, first: str
):
    event_id = await listing.create(client)
    if listing is LAN:
        # Its owner couldn't leave it before it's over.
        await change_event(event_id, **over())
    claim_id, host = await new_claim(client, event_id)
    await add_player_profile(host)
    path = "/users/me/profiles/host" if leaving == "profile" else "/users/me"

    def start(what: str) -> asyncio.Task[httpx.Response]:
        return asyncio.create_task(
            approve(client, claim_id, staff)
            if what == "approve"
            else client.delete(path, headers=host.headers)
        )

    async with rows_held(select(UsersParent).where(UsersParent.id == host.id)):
        started = start(first)
        await requests_waiting(1)
        then = start("leave" if first == "approve" else "approve")
        await requests_waiting(2)
    outcomes = [await started, await then]

    assert outcomes[0].is_success, outcomes[0].text
    if first == "approve":
        assert outcomes[1].is_success, outcomes[1].text
    else:
        assert outcomes[1].status_code == (409 if leaving == "profile" else 404)
    assert (await claim_page(client, event_id, await create_account("host")))["owned"] is False
    # Nothing shows yet which claim an owner came from, or a platform's host.
    async with AsyncSessionLocal() as db:
        event = await db.get_one(Events, event_id)
        assert (event.host_profile_id, event.approved_claim_id) == (None, None)


async def test_a_host_whose_claim_is_about_to_lose_can_delete_their_account(
    client: httpx.AsyncClient, staff: Account
):
    event_id = await LAN.create(client)
    claim_id, _ = await new_claim(client, event_id)
    lost_id, lost_host = await new_claim(client, event_id)

    async with rows_held(select(EventClaims).where(EventClaims.id == uuid.UUID(lost_id))):
        # Waits for the claim, once it has its account.
        leaving = asyncio.create_task(client.delete("/users/me", headers=lost_host.headers))
        await requests_waiting(1)
        approving = asyncio.create_task(approve(client, claim_id, staff))
        await requests_waiting(2)
    left, response = await asyncio.gather(leaving, approving)

    assert (left.status_code, response.status_code) == (204, 204), (left.text, response.text)
    reviewed = (await claims_page(client, staff, "reviewed"))["listings"]
    assert [each["claims"][0]["id"] for each in reviewed] == [claim_id]
