import uuid

import httpx
import pytest
from sqlalchemy import delete

from app.core.db import AsyncSessionLocal
from app.models.host_data import WagerEvents
from tests.support.accounts import Account, set_verified
from tests.support.claim_review import (
    CLAIMS,
    EVERY_LISTING,
    LAN,
    LEAGUE_PARENT,
    WAGER,
    ClaimableKind,
    approve,
    approved,
    claim_in,
    claims_page,
    new_claim,
    reject,
    rejected,
)
from tests.support.fake_resend import FakeResend
from tests.support.fake_supabase import FakeSupabase
from tests.support.responses import assert_refused, json_object

# What the admin dashboard's Claims tab shows uSync staff. Why a claim can't be approved is in
# test_approving_event_claims.

every_listing = pytest.mark.parametrize("listing", EVERY_LISTING, ids=lambda listing: listing.kind)


@pytest.fixture(autouse=True)
def outside(storage: FakeSupabase, fake_resend: FakeResend) -> None:
    """Every claim has a picture, and uSync is emailed about it."""


async def test_a_waiting_claim_shows_everything_staff_need_to_judge_it(
    client: httpx.AsyncClient, staff: Account
):
    event_id = await LAN.create(client)
    claim_id, host = await new_claim(client, event_id)

    page = await claims_page(client, staff)

    [listed] = page["listings"]
    assert listed["listing"] == {
        "eventId": str(event_id),
        "name": "Frag Fest",
        "kind": "lan",
        "path": "/lans/frag-fest",
        "verified": False,
    }
    [claim] = listed["claims"]
    assert claim.pop("createdAt")
    assert claim == {
        "id": claim_id,
        "status": "pending",
        "accountEmail": host.email,
        "hostProfile": {
            "type": "host",
            "username": host.username,
            "public_id": host.profile_public_id,
            "profile_picture": None,
        },
        "role": "organizer",
        "contactMethod": "discord",
        "contact": "fragfest",
        "description": "I run this event with the same crew every year.",
        "hasProof": True,
        "reviewedAt": None,
        "staffNote": None,
        "reasonForHost": None,
        "cantApproveReason": None,
        "cantRejectReason": None,
        "cantUndoReason": None,
        "losesBadge": False,
        "losesHeaderImage": False,
        "divisions": [],
    }
    assert page["nextCursor"] is None


@every_listing
async def test_a_listing_of_every_kind_links_to_its_page(
    client: httpx.AsyncClient, staff: Account, listing: ClaimableKind
):
    await new_claim(client, await listing.create(client))

    [listed] = (await claims_page(client, staff))["listings"]

    shown = listed["listing"]
    assert (shown["name"], shown["kind"], shown["path"]) == (
        "Frag Fest",
        listing.kind,
        listing.path,
    )


async def test_claims_on_one_listing_are_together_and_the_longest_waiting_listing_is_first(
    client: httpx.AsyncClient, staff: Account
):
    lan, wager = await LAN.create(client), await WAGER.create(client)
    first, _ = await new_claim(client, lan)
    second, _ = await new_claim(client, wager)
    third, _ = await new_claim(client, lan)

    page = await claims_page(client, staff, limit=1)
    next_page = await claims_page(client, staff, limit=1, cursor=page["nextCursor"])

    shown = [
        [claim["id"] for claim in listed["claims"]]
        for listed in page["listings"] + next_page["listings"]
    ]
    assert shown == [[first, third], [second]]
    assert next_page["nextCursor"] is None


async def test_reviewed_claims_are_listed_apart_the_latest_first(
    client: httpx.AsyncClient, staff: Account
):
    first, _ = await new_claim(client, await LAN.create(client))
    second, _ = await new_claim(client, await WAGER.create(client))
    assert (await approve(client, second, staff, note="Known host")).status_code == 204
    await approved(client, first, staff)

    assert (await claims_page(client, staff))["listings"] == []
    page = await claims_page(client, staff, "reviewed", limit=1)
    next_page = await claims_page(client, staff, "reviewed", limit=1, cursor=page["nextCursor"])

    [latest], [older] = (
        [claim for listed in each["listings"] for claim in listed["claims"]]
        for each in (page, next_page)
    )
    assert (latest["id"], older["id"]) == (first, second)
    assert (older["status"], older["staffNote"]) == ("approved", "Known host")
    assert older["reviewedAt"] is not None
    assert older["cantApproveReason"] is None
    assert next_page["nextCursor"] is None


@pytest.mark.parametrize("which", ["waiting", "reviewed"])
async def test_a_listing_with_only_half_its_rows_is_left_out_of_the_claims_tab(
    client: httpx.AsyncClient, staff: Account, caplog: pytest.LogCaptureFixture, which: str
):
    broken_id, lan_id = await WAGER.create(client), await LAN.create(client)
    broken, _ = await new_claim(client, broken_id)
    claim_id, _ = await new_claim(client, lan_id)
    if which == "reviewed":
        await rejected(client, broken, staff)
        await rejected(client, claim_id, staff)
    # As db-tools leaves a platform when the second half of its delete fails.
    async with AsyncSessionLocal.begin() as db:
        await db.execute(delete(WagerEvents).where(WagerEvents.event_id == broken_id))

    page = await claims_page(client, staff, which)

    assert [listed["claims"][0]["id"] for listed in page["listings"]] == [claim_id]
    assert str(broken_id) in caplog.text
    assert_refused(
        await reject(client, broken, staff),
        404,
        "This claim is gone. Its account or its listing was deleted.",
    )


async def test_everyone_but_staff_is_refused(client: httpx.AsyncClient):
    claim_id, host = await new_claim(client, await LAN.create(client))

    for refused in (
        await client.get(CLAIMS, headers=host.headers),
        await client.get(f"{CLAIMS}/{claim_id}/proof", headers=host.headers),
        await approve(client, claim_id, host),
    ):
        assert_refused(refused, 403, "Admins only")


async def test_the_proof_picture_opens_through_a_link_that_soon_expires(
    client: httpx.AsyncClient, staff: Account, storage: FakeSupabase
):
    claim_id, _ = await new_claim(client, await LAN.create(client))
    url = f"{CLAIMS}/{claim_id}/proof"

    link = json_object(await client.get(url, headers=staff.headers))["url"]

    assert storage.opened(link)
    assert storage.signed_for_seconds[-1] == 600
    storage.is_down = True
    assert_refused(
        await client.get(url, headers=staff.headers),
        502,
        "Could not open the proof picture. Try again.",
    )


async def test_an_unknown_claim_has_no_proof_picture(client: httpx.AsyncClient, staff: Account):
    assert_refused(
        await client.get(f"{CLAIMS}/{uuid.uuid4()}/proof", headers=staff.headers),
        404,
        "This claim is gone. Its account or its listing was deleted.",
    )


# ---- what approving costs the listing ----------------------------------------------------


@every_listing
async def test_a_verified_listing_loses_its_badge_to_an_unverified_host(
    client: httpx.AsyncClient, staff: Account, listing: ClaimableKind
):
    event_id = await listing.create(client, verified=True)
    unverified, _ = await new_claim(client, event_id)
    verified, verified_host = await new_claim(client, event_id)
    await set_verified(verified_host)

    loses = await claim_in(client, staff, unverified)
    keeps = await claim_in(client, staff, verified)

    # It has no Header Image of its own.
    assert (loses["losesBadge"], loses["losesHeaderImage"]) == (True, False)
    assert (keeps["losesBadge"], keeps["losesHeaderImage"]) == (False, False)


async def test_an_event_loses_its_own_header_image_with_its_badge(
    client: httpx.AsyncClient, staff: Account
):
    event_id = await LAN.create(client, verified=True, header_img="header.webp")
    claim_id, _ = await new_claim(client, event_id)
    assert (await claim_in(client, staff, claim_id))["losesHeaderImage"] is True

    await approved(client, claim_id, staff)

    assert json_object(await client.get(LAN.page))["header_img"] != "header.webp"


@pytest.mark.parametrize("listing", [WAGER, LEAGUE_PARENT], ids=lambda listing: listing.kind)
async def test_platforms_and_league_parents_keep_their_own_header_image(
    client: httpx.AsyncClient, staff: Account, listing: ClaimableKind
):
    # They show it without being verified too.
    event_id = await listing.create(client, verified=True, header_img="header.webp")
    claim_id, _ = await new_claim(client, event_id)

    claim = await claim_in(client, staff, claim_id)

    assert (claim["losesBadge"], claim["losesHeaderImage"]) == (True, False)


async def test_an_unverified_listing_has_nothing_to_lose(client: httpx.AsyncClient, staff: Account):
    claim_id, _ = await new_claim(client, await LAN.create(client, header_img="header.webp"))

    claim = await claim_in(client, staff, claim_id)

    assert (claim["losesBadge"], claim["losesHeaderImage"]) == (False, False)
