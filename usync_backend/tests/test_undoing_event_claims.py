import asyncio
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.host_data import Events, LanEvents, LeagueParentEvents
from tests.support.accounts import (
    Account,
    create_account,
    create_staff,
    make_staff,
    set_verified,
)
from tests.support.audit_log import logged_details, staff_actions_logged
from tests.support.claim_review import (
    EVERY_LISTING,
    LAN,
    LEAGUE_PARENT,
    TOURNAMENT,
    WAGER,
    ClaimableKind,
    approve,
    approved,
    backdate_claim,
    change_event,
    claim_in,
    emails_to,
    filed_claim,
    new_claim,
    rejected,
    to_undo,
    undo,
    undone,
)
from tests.support.converting import conversion_form, convert
from tests.support.event_claims import claim_page
from tests.support.fake_resend import FakeResend
from tests.support.fake_supabase import FakeSupabase
from tests.support.hosted_events import (
    add_event_admin_to,
    admin_invites,
    event_page,
    invite_event_admin,
)
from tests.support.listed_brackets import create_bracket
from tests.support.listings import autumn_league
from tests.support.locks import requests_waiting, rows_held
from tests.support.notifications import notifications
from tests.support.own_listings import own_listed
from tests.support.passes import Lan, add_tier
from tests.support.responses import assert_refused, json_object
from tests.support.staff_listings import STAFF_LEAGUE, edit_listing, post_listing

# uSync staff taking a listing back from a host whose Event Claim they approved. Who may is also in
# test_event_permissions, and when in test_event_stages.

REASON = "You don't run this event."
CHANGED = "This league's divisions have changed since you opened the claim. Check them again."
NOT_FROM_THIS_CLAIM = "This listing's owner didn't come from this claim, so it can't be undone."


@pytest.fixture(autouse=True)
def outside(storage: FakeSupabase, fake_resend: FakeResend) -> None:
    """Every claim has a picture, and hosts are emailed about theirs."""


async def approved_claim(
    client: httpx.AsyncClient, staff: Account, event_id: object
) -> tuple[str, Account]:
    """The id of a new host's claim, once it made them the owner, and the host."""

    claim_id, host = await new_claim(client, event_id)
    await approved(client, claim_id, staff)
    return claim_id, host


async def is_owned(client: httpx.AsyncClient, event_id: object) -> bool:
    owned: bool = (await claim_page(client, event_id, await create_account("host")))["owned"]
    return owned


async def assert_cant_undo(
    client: httpx.AsyncClient, claim_id: str, staff: Account, status_code: int, reason: str
) -> None:
    """The Claims tab gives the reason, and both looking at what it takes back and undoing refuse."""

    assert (await claim_in(client, staff, claim_id, "reviewed"))["cantUndoReason"] == reason
    assert_refused(await to_undo(client, claim_id, staff), status_code, reason)
    assert_refused(await undo(client, claim_id, staff), status_code, reason)
    assert (await claim_in(client, staff, claim_id, "reviewed"))["status"] == "approved"


# ---- the listing --------------------------------------------------------------------------


@pytest.mark.parametrize("listing", EVERY_LISTING, ids=lambda listing: listing.kind)
async def test_an_undone_listing_has_no_owner_or_host_and_anyone_can_claim_it(
    client: httpx.AsyncClient, staff: Account, listing: ClaimableKind
):
    event_id = await listing.create(client)
    claim_id, host = await approved_claim(client, staff, event_id)
    page = json_object(await client.get(listing.page))
    assert (page["host"]["username"], page["has_owner"]) == (host.username, True)
    assert (await claim_in(client, staff, claim_id, "reviewed"))["cantUndoReason"] is None

    await undone(client, claim_id, staff)

    page = json_object(await client.get(listing.page))
    assert (page["host"], page["has_owner"]) == (None, False)
    assert await own_listed(client, host) == []
    shown = await claim_in(client, staff, claim_id, "reviewed")
    assert (shown["status"], shown["reasonForHost"], shown["cantUndoReason"]) == (
        "revoked",
        REASON,
        None,
    )
    _, next_host = await approved_claim(client, staff, event_id)
    page = json_object(await client.get(listing.page))
    assert page["host"]["username"] == next_host.username


@pytest.mark.parametrize("stored", [True, False])
async def test_its_stored_verified_flag_counts_again_at_once(
    client: httpx.AsyncClient, staff: Account, stored: bool
):
    event_id = await LAN.create(client, verified=stored)
    claim_id, host = await approved_claim(client, staff, event_id)
    await set_verified(host, not stored)
    assert json_object(await client.get(LAN.page))["verified"] is not stored
    # Cached.
    await client.get("/events/Halo/verified")

    await undone(client, claim_id, staff)

    assert json_object(await client.get(LAN.page))["verified"] is stored
    listed = (await client.get("/events/Halo/verified")).text
    assert (str(event_id) in listed) is stored


async def test_a_cancelled_event_can_be_taken_back(client: httpx.AsyncClient, staff: Account):
    event_id = await LAN.create(client)
    claim_id, host = await approved_claim(client, staff, event_id)
    await change_event(event_id, cancelled_at=clock.now(), cancel_reason="host")

    await undone(client, claim_id, staff)

    assert await own_listed(client, host) == []


async def test_when_the_claim_was_reviewed_stays(client: httpx.AsyncClient, staff: Account):
    claim_id, _ = await approved_claim(client, staff, await LAN.create(client))
    await backdate_claim(claim_id, days=30)
    reviewed_at = (await claim_in(client, staff, claim_id, "reviewed"))["reviewedAt"]

    await undone(client, claim_id, staff)

    assert (await claim_in(client, staff, claim_id, "reviewed"))["reviewedAt"] == reviewed_at


async def test_undoing_is_audit_logged(client: httpx.AsyncClient, staff: Account):
    event_id = await LAN.create(client)
    claim_id, host = await approved_claim(client, staff, event_id)

    await undone(client, claim_id, staff)

    assert await logged_details("event_claim_undo", staff) == {
        "claim_id": claim_id,
        "event_id": str(event_id),
        "event_name": "Frag Fest",
        "account_id": str(host.id),
        "reason": REASON,
        "event_admins_removed": "",
    }


# ---- what stays ---------------------------------------------------------------------------


async def test_staff_see_the_images_and_address_it_has_now_and_they_stay(
    client: httpx.AsyncClient, staff: Account
):
    event_id = await LAN.create(
        client,
        location="Chicago, IL",
        banner_img="https://example.com/banner.webp",
        header_img="https://example.com/header.webp",
        details=["Bring your own controller."],
    )
    async with AsyncSessionLocal.begin() as db:
        lan = await db.get_one(LanEvents, event_id)
        lan.typed_address, lan.pin_state = "1 Main St, Suite 4", "waiting"
    claim_id, _ = await approved_claim(client, staff, event_id)

    shown = json_object(await to_undo(client, claim_id, staff))

    assert shown == {
        "listing": {
            "eventId": str(event_id),
            "name": "Frag Fest",
            "kind": "lan",
            "path": "/lans/frag-fest",
            "verified": False,
        },
        # Though an unverified host's event doesn't show its header.
        "images": {
            "bannerImg": "https://example.com/banner.webp",
            "headerImg": "https://example.com/header.webp",
        },
        "location": "Chicago, IL",
        "address": "1 Main St, Suite 4",
        "divisions": [],
    }
    await undone(client, claim_id, staff)
    page = json_object(await client.get(LAN.page))
    assert (page["banner_img"], page["location"], page["details"]) == (
        "https://example.com/banner.webp",
        "Chicago, IL",
        ["Bring your own controller."],
    )


@pytest.mark.parametrize("listing", [TOURNAMENT, WAGER, LEAGUE_PARENT], ids=lambda kind: kind.kind)
async def test_a_listing_with_no_images_or_address_says_so(
    client: httpx.AsyncClient, staff: Account, listing: ClaimableKind
):
    claim_id, _ = await approved_claim(client, staff, await listing.create(client))

    shown = json_object(await to_undo(client, claim_id, staff))

    assert shown["images"] == {"bannerImg": None, "headerImg": None}
    assert (shown["location"], shown["address"]) == (None, None)


# ---- those running its bracket --------------------------------------------------------------


async def lan_with_bracket(client: httpx.AsyncClient, staff: Account) -> tuple[uuid.UUID, str]:
    """A listed LAN nobody owns. Its id, and its bracket's public id."""

    event_id = uuid.UUID(str(await LAN.create(client)))
    lan = Lan(event_id, "frag-fest")
    await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=2)
    public_id: str = json_object(await create_bracket(client, staff, lan), 201)["public_id"]
    return event_id, public_id


async def accept(client: httpx.AsyncClient, invited: Account, invite_id: str) -> httpx.Response:
    """Accepts an invite to be an event admin."""

    return await client.post(
        f"/brackets/admin-invites/{invite_id}", json={"accept": True}, headers=invited.headers
    )


async def test_event_admins_and_invites_go_with_the_owner_and_the_bracket_stays(
    client: httpx.AsyncClient, staff: Account
):
    event_id, public_id = await lan_with_bracket(client, staff)
    claim_id, host = await approved_claim(client, staff, event_id)
    admin = await add_event_admin_to(client, public_id, host)
    invited = await create_account()
    json_object(await invite_event_admin(client, public_id, host, invited))
    [invite] = await admin_invites(client, invited)
    assert (await event_page(client, public_id, admin))["canManage"] is True

    await undone(client, claim_id, staff)

    for account in (host, admin, invited):
        page = await client.get(f"/brackets/{public_id}", headers=account.headers)
        assert page.status_code == 404 or page.json()["canManage"] is False
        hosting = json_object(await client.get("/brackets/hosting", headers=account.headers))
        assert hosting["events"] == []
        entrants = await client.get(f"/brackets/{public_id}/lan-entrants", headers=account.headers)
        assert_refused(entrants, 403, "Admins only")
    assert await admin_invites(client, invited) == []
    assert_refused(await accept(client, invited, invite["id"]), 404, "Invite not found.")
    kept = await event_page(client, public_id, staff)
    assert (kept["admins"], kept["isEventOwner"]) == ([], False)
    logged = await logged_details("event_claim_undo", staff)
    assert logged["event_admins_removed"] == ", ".join(sorted([admin.username, invited.username]))


async def test_an_invite_accepted_during_the_undo_gives_nothing(
    client: httpx.AsyncClient, staff: Account
):
    event_id, public_id = await lan_with_bracket(client, staff)
    claim_id, host = await approved_claim(client, staff, event_id)
    invited = await create_account()
    json_object(await invite_event_admin(client, public_id, host, invited))
    [invite] = await admin_invites(client, invited)

    async with rows_held(select(Events).where(Events.id == event_id)):
        undoing = asyncio.create_task(undo(client, claim_id, staff))
        await requests_waiting(1)
        accepting = asyncio.create_task(accept(client, invited, invite["id"]))
        await requests_waiting(2)

    assert (await undoing).status_code == 204
    assert_refused(await accepting, 404, "Invite not found.")
    assert (await event_page(client, public_id, staff))["admins"] == []


# ---- the host -----------------------------------------------------------------------------


@pytest.mark.parametrize("listing", EVERY_LISTING, ids=lambda listing: listing.kind)
async def test_the_host_is_told_why_and_can_file_again(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend, listing: ClaimableKind
):
    event_id = await listing.create(client)
    claim_id, host = await new_claim(client, event_id)
    assert (await approve(client, claim_id, staff, note="Seems shady")).status_code == 204
    fake_resend.emails.clear()

    response = await undo(client, claim_id, staff, reason=f"  {REASON} ")

    assert response.status_code == 204, response.text
    told = (await notifications(client, host))["event_claim_undone"]
    assert told == {
        "event_id": str(event_id),
        "event_name": "Frag Fest",
        "event_path": listing.path,
        "reason": REASON,
    }
    [email] = emails_to(fake_resend, host)
    assert email["subject"] == "You no longer own Frag Fest on uSync"
    assert "You don&#x27;t run this event." in email["html"]
    assert "contact@usync.gg" in email["html"]
    for private in ("Seems shady", staff.email, staff.username):
        assert private not in f"{told}{email}"
    page = await claim_page(client, event_id, host)
    assert page["last_refusal"] == {"status": "revoked", "reason": REASON}
    assert (page["owned"], page["pending_claim"]) == (False, False)

    again = await filed_claim(client, event_id, host)
    await approved(client, again, staff)

    assert await is_owned(client, event_id)
    # Only the claim they own it by now.
    assert (await claim_in(client, staff, again, "reviewed"))["cantUndoReason"] is None


@pytest.mark.parametrize("reason", ["", "   ", "x" * 2001], ids=["empty", "blank", "too long"])
async def test_undoing_needs_a_reason(client: httpx.AsyncClient, staff: Account, reason: str):
    event_id = await LAN.create(client)
    claim_id, _ = await approved_claim(client, staff, event_id)

    refused = await undo(client, claim_id, staff, reason=reason)

    assert refused.status_code == 422, refused.text
    assert await is_owned(client, event_id)


# ---- when it can't be undone --------------------------------------------------------------


async def test_an_event_that_became_hosted_keeps_its_owner(
    client: httpx.AsyncClient, staff: Account
):
    event_id = await TOURNAMENT.create(client)
    claim_id, host = await approved_claim(client, staff, event_id)
    json_object(await convert(client, event_id, host, conversion_form(host)))

    await assert_cant_undo(
        client, claim_id, staff, 409, "uSync hosts this event now, so its owner can't be removed."
    )


async def test_an_owner_who_didnt_come_from_the_claim(client: httpx.AsyncClient, staff: Account):
    event_id = await LAN.create(client)
    claim_id, _ = await approved_claim(client, staff, event_id)
    await change_event(event_id, approved_claim_id=None)

    await assert_cant_undo(client, claim_id, staff, 409, NOT_FROM_THIS_CLAIM)
    assert await is_owned(client, event_id)


async def test_a_listing_nobody_owns_any_more(client: httpx.AsyncClient, staff: Account):
    event_id = await LAN.create(client)
    claim_id, _ = await approved_claim(client, staff, event_id)
    await change_event(event_id, user_id=None, host_profile_id=None, approved_claim_id=None)

    await assert_cant_undo(
        client,
        claim_id,
        staff,
        409,
        "Nobody owns this listing any more, so there's nothing to undo.",
    )


@pytest.mark.parametrize("listing", [LAN, WAGER], ids=lambda listing: listing.kind)
async def test_staff_cant_undo_their_own_claim(
    client: httpx.AsyncClient, staff: Account, listing: ClaimableKind
):
    claim_id, host = await approved_claim(client, staff, await listing.create(client))
    await make_staff(host)

    await assert_cant_undo(
        client,
        claim_id,
        host,
        403,
        "This is your own claim. Ask another staff member to review it.",
    )


async def test_only_an_approved_claim_can_be_undone_and_only_once(
    client: httpx.AsyncClient, staff: Account
):
    event_id = await LAN.create(client)
    waiting, _ = await new_claim(client, event_id)
    turned_down, _ = await new_claim(client, event_id)
    await rejected(client, turned_down, staff)
    for claim_id in (waiting, turned_down):
        for response in (
            await undo(client, claim_id, staff),
            await to_undo(client, claim_id, staff),
        ):
            assert_refused(response, 409, "This claim wasn't approved, so there's nothing to undo.")
    assert (await claim_in(client, staff, waiting))["cantUndoReason"] is None
    await approved(client, waiting, staff)
    await undone(client, waiting, staff)

    again = await undo(client, waiting, staff)

    assert_refused(again, 409, "This claim's approval has already been undone.")
    assert len(await staff_actions_logged("event_claim_undo")) == 1


async def test_an_unknown_claim(client: httpx.AsyncClient, staff: Account):
    gone = "This claim is gone. Its account or its listing was deleted."
    assert_refused(await to_undo(client, uuid.uuid4(), staff), 404, gone)
    assert_refused(await undo(client, uuid.uuid4(), staff), 404, gone)


# ---- a League Parent and its divisions -----------------------------------------------------


async def division(name: str, **fields: Any) -> uuid.UUID:
    return await autumn_league(name=name, path=f"/{name.lower()}", group="Frag Fest", **fields)


@pytest.fixture
async def parent(client: httpx.AsyncClient) -> uuid.UUID:
    return uuid.UUID(str(await LEAGUE_PARENT.create(client)))


async def divisions_to_undo(
    client: httpx.AsyncClient, staff: Account, claim_id: str
) -> list[tuple[str, str]]:
    shown = json_object(await to_undo(client, claim_id, staff))
    return [(each["listing"]["name"], each["listing"]["eventId"]) for each in shown["divisions"]]


async def post_division(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
) -> httpx.Response:
    """Staff post the Autumn League under the parent."""

    return await post_listing(client, staff, STAFF_LEAGUE | {"leagueParent": str(parent)})


async def test_the_divisions_that_came_with_the_claim_are_listed_later_ones_too(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    gold = await division("Gold", banner_img="https://example.com/gold.webp")
    silver, left_out = await division("Silver"), await division("Bronze")
    await division("Taken", owner=await create_account("host"))
    claim_id, _ = await new_claim(client, parent)
    await approve(client, claim_id, staff, included=[gold, silver], left_out=[left_out])
    later = json_object(await post_division(client, staff, parent), 201)["id"]
    # One that left the parent is still the host's because of the claim.
    json_object(await edit_listing(client, staff, silver, leagueParent=None))
    await change_event(gold, cancelled_at=clock.now(), cancel_reason="host")

    assert await divisions_to_undo(client, staff, claim_id) == [
        ("Autumn League", later),
        ("Gold", str(gold)),
        ("Silver", str(silver)),
    ]
    shown = json_object(await to_undo(client, claim_id, staff))
    assert shown["divisions"][1]["images"] == {
        "bannerImg": "https://example.com/gold.webp",
        "headerImg": None,
    }


async def test_ticked_divisions_go_with_the_parent_and_unticked_ones_stay(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    gold, silver = await division("Gold"), await division("Silver")
    claim_id, host = await new_claim(client, parent)
    await approve(client, claim_id, staff, included=[gold, silver])

    response = await undo(client, claim_id, staff, included=[gold], left_out=[silver])

    assert response.status_code == 204, response.text
    assert not await is_owned(client, parent)
    assert not await is_owned(client, gold)
    assert [event["id"] for event in await own_listed(client, host)] == [str(silver)]
    page = json_object(await client.get("/events/leagues/Halo/silver/information"))
    assert page["host"]["username"] == host.username
    # Told once, of the parent.
    told = (await client.get("/notifications", headers=host.headers)).json()
    assert [each["type"] for each in told] == ["event_claim_undone", "event_claim_approved"]
    logged = await logged_details("event_claim_undo", staff)
    assert (logged["divisions"], logged["divisions_left_out"]) == (str(gold), str(silver))


async def test_the_hosts_own_claim_on_a_division_is_only_undone_with_the_parents(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    gold = await division("Gold")
    claim_id, host = await new_claim(client, parent)
    own_claim = await filed_claim(client, gold, host)
    await approve(client, claim_id, staff, included=[gold])

    await assert_cant_undo(
        client,
        own_claim,
        staff,
        409,
        "This host got it with their claim on Frag Fest, so it can only be taken back by undoing "
        "that one.",
    )

    await undo(client, claim_id, staff, included=[gold])

    assert (await claim_in(client, staff, own_claim, "reviewed"))["status"] == "revoked"
    assert (await claim_page(client, gold, host))["last_refusal"] == {
        "status": "revoked",
        "reason": REASON,
    }


async def test_a_division_added_since_staff_looked_isnt_left_behind(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    gold = await division("Gold")
    claim_id, _ = await new_claim(client, parent)
    await approve(client, claim_id, staff, included=[gold])
    later = json_object(await post_division(client, staff, parent), 201)["id"]

    for seen in ([gold], None):
        assert_refused(await undo(client, claim_id, staff, included=seen), 409, CHANGED)
    assert await is_owned(client, parent)
    assert await is_owned(client, gold)

    response = await undo(client, claim_id, staff, included=[gold, later])
    assert response.status_code == 204, response.text


async def test_something_the_claim_didnt_give_cant_be_taken_with_it(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    owner = await create_account("host")
    others = await division("Gold", owner=owner)
    claim_id, _ = await approved_claim(client, staff, parent)

    refused = await undo(client, claim_id, staff, included=[others])

    assert_refused(refused, 409, CHANGED)
    assert [event["id"] for event in await own_listed(client, owner)] == [str(others)]


@pytest.mark.parametrize("first", ["join", "undo"])
async def test_a_division_joining_during_the_undo_is_never_left_behind(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID, first: str
):
    claim_id, _ = await approved_claim(client, staff, parent)
    other_staff = await create_staff()

    def start(what: str) -> asyncio.Task[httpx.Response]:
        return asyncio.create_task(
            undo(client, claim_id, staff)
            if what == "undo"
            else post_division(client, other_staff, parent)
        )

    # What each locks last: posting reads the parent's own row, and an undo locks its event.
    held = (
        select(LeagueParentEvents).where(LeagueParentEvents.id == parent)
        if first == "join"
        else select(Events).where(Events.id == parent)
    )
    async with rows_held(held):
        started = start(first)
        await requests_waiting(1)
        then = start("undo" if first == "join" else "join")
        await requests_waiting(2)
    outcomes = {first: await started, "then": await then}

    if first == "join":
        joined = json_object(outcomes["join"], 201)
        assert_refused(outcomes["then"], 409, CHANGED)
        assert await is_owned(client, joined["id"])
        assert await is_owned(client, parent)
    else:
        assert outcomes["undo"].status_code == 204, outcomes["undo"].text
        # Nobody owned the parent by then.
        assert not await is_owned(client, json_object(outcomes["then"], 201)["id"])
