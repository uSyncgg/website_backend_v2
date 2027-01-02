import httpx
import pytest

from tests.support.accounts import Account, create_account, create_staff
from tests.support.claim_review import (
    CONVENTION,
    EVERY_LISTING,
    HEAD_TO_HEAD,
    LAN,
    LEAGUE,
    LEAGUE_PARENT,
    TOURNAMENT,
    WAGER,
    ClaimableKind,
    approved,
    claim_in,
    filed_claim,
    new_claim,
)
from tests.support.event_claims import claim_page, file_claim
from tests.support.fake_resend import FakeResend
from tests.support.fake_supabase import FakeSupabase
from tests.support.responses import assert_refused, json_object

# A host asking to own something listed. Cancelled, hosted and unknown events are in
# test_claiming_listed_tournaments and test_cancelling_any_event.


@pytest.mark.parametrize(
    ("listing", "event_type"),
    [
        (LAN, "lan"),
        (CONVENTION, "lan"),
        (LEAGUE, "league"),
        (LEAGUE_PARENT, "league"),
        (TOURNAMENT, "tournament"),
        (WAGER, "wager"),
        (HEAD_TO_HEAD, "head-to-head"),
    ],
    ids=lambda value: value.kind if isinstance(value, ClaimableKind) else "",
)
async def test_the_claim_page_says_what_it_is_and_what_the_live_site_calls_it(
    client: httpx.AsyncClient, listing: ClaimableKind, event_type: str
):
    shown = await claim_page(client, await listing.create(client), await create_account("host"))

    assert (shown["kind"], shown["event_type"]) == (listing.kind, event_type)


@pytest.mark.parametrize("listing", EVERY_LISTING, ids=lambda listing: listing.kind)
async def test_a_host_can_claim_a_listing_of_every_kind_that_has_no_owner(
    client: httpx.AsyncClient,
    storage: FakeSupabase,
    fake_resend: FakeResend,
    listing: ClaimableKind,
):
    event_id, host = await listing.create(client), await create_account("host")
    before = await claim_page(client, event_id, host)
    assert (before["name"], before["owned"], before["pending_claim"]) == ("Frag Fest", False, False)

    claim = json_object(await file_claim(client, event_id, host), 201)

    # Nothing that's only for uSync staff comes back.
    assert set(claim) == {"id", "event_id", "status", "created_at"}
    assert (claim["event_id"], claim["status"]) == (str(event_id), "pending")
    assert (await claim_page(client, event_id, host))["pending_claim"] is True
    assert [email["to"] for email in fake_resend.emails] == [["contact@usync.gg"]]


async def test_usync_is_emailed_about_a_claim_without_its_picture_or_explanation(
    client: httpx.AsyncClient, storage: FakeSupabase, fake_resend: FakeResend
):
    event_id, host = await LAN.create(client), await create_account("host")

    await filed_claim(client, event_id, host)

    [email] = fake_resend.emails
    assert email["to"] == ["contact@usync.gg"]
    assert email["subject"] == "New event claim: Frag Fest"
    assert "Frag Fest" in email["html"] and host.email in email["html"]
    assert 'href="https://www.usync.gg/admin/analytics?tab=claims"' in email["html"]
    # What the host typed, and where the picture is.
    for private in ("same crew every year", "fragfest", "event_proof_images", ".webp", "/storage/"):
        assert private not in email["html"]
    assert storage.signed_for_seconds == []


async def test_the_email_says_what_kind_of_listing_it_is(
    client: httpx.AsyncClient, storage: FakeSupabase, fake_resend: FakeResend
):
    await new_claim(client, await LEAGUE_PARENT.create(client))

    [email] = fake_resend.emails
    assert "Frag Fest (league parent)" in email["html"]


async def test_only_an_account_with_a_host_profile_can_claim(client: httpx.AsyncClient):
    assert_refused(
        await file_claim(client, await LAN.create(client), await create_account("player")),
        403,
        "Only host accounts can claim events. Make a host profile first.",
    )


async def test_a_listing_with_an_owner_cant_be_claimed(client: httpx.AsyncClient):
    event_id = await LAN.create(client, owner=await create_account("host"))

    assert_refused(
        await file_claim(client, event_id, await create_account("host")),
        409,
        "This event already has an owner on uSync.",
    )


async def test_a_host_can_have_one_claim_waiting_on_each_listing(
    client: httpx.AsyncClient, storage: FakeSupabase, fake_resend: FakeResend
):
    event_id = await LAN.create(client)
    _, host = await new_claim(client, event_id)

    assert_refused(
        await file_claim(client, event_id, host),
        409,
        "You already have a claim for this event under review.",
    )
    json_object(await file_claim(client, await WAGER.create(client), host), 201)


async def test_a_claim_needs_a_picture_as_proof(client: httpx.AsyncClient):
    event_id, host = await LAN.create(client), await create_account("host")

    assert_refused(
        await file_claim(client, event_id, host, proof=b"not an image"), 422, "Invalid image"
    )
    assert (await claim_page(client, event_id, host))["pending_claim"] is False


async def test_a_claim_isnt_filed_if_its_picture_cant_be_stored(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    event_id, host = await LAN.create(client), await create_account("host")
    storage.is_down = True

    refused = await file_claim(client, event_id, host)

    assert_refused(refused, 502, "Could not save your proof picture. Try again.")
    assert (await claim_page(client, event_id, host))["pending_claim"] is False


async def test_a_claim_is_refused_if_the_listing_gets_an_owner_during_the_upload(
    client: httpx.AsyncClient, storage: FakeSupabase, fake_resend: FakeResend
):
    event_id, staff = await LAN.create(client), await create_staff()
    first_claim, _ = await new_claim(client, event_id)
    late_host = await create_account("host")
    pictures = set(storage.files)

    async def approve_the_first() -> None:
        storage.before_uploaded = None
        await approved(client, first_claim, staff)

    storage.before_uploaded = approve_the_first

    assert_refused(
        await file_claim(client, event_id, late_host),
        409,
        "This event already has an owner on uSync.",
    )
    # Its picture doesn't stay behind.
    assert set(storage.files) == pictures


async def test_a_claim_is_still_filed_if_its_email_to_usync_fails(
    client: httpx.AsyncClient, storage: FakeSupabase, fake_resend: FakeResend, staff: Account
):
    fake_resend.down = True

    claim_id = await filed_claim(client, await LAN.create(client), await create_account("host"))

    assert (await claim_in(client, staff, claim_id))["status"] == "pending"
