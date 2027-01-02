import asyncio

import httpx
import pytest
from sqlalchemy import select

from app.models.host_data import EventDrafts
from app.services.sweeper import sweep_once
from tests.support.accounts import Account, create_account, create_staff
from tests.support.claim_review import (
    CLAIMS,
    LAN,
    WAGER,
    approved,
    backdate_claim,
    claim_in,
    filed_claim,
    new_claim,
)
from tests.support.event_claims import file_claim
from tests.support.event_drafts import start_draft
from tests.support.event_endings import End, every_ending, leave
from tests.support.fake_supabase import FakeSupabase
from tests.support.information_pages import LAN_PAGE
from tests.support.league_parents import delete_league_parent, new_league_parent
from tests.support.locks import requests_waiting, rows_held
from tests.support.passes import Lan, create_lan
from tests.support.responses import assert_refused

# When the proof picture of an Event Claim is deleted. Who can open one is in test_claims_tab.

pytestmark = pytest.mark.usefixtures("storage", "fake_resend")


def picture_of(claim_id: str, host: Account) -> str:
    return f"event_proof_images/{host.id}/{claim_id}.webp"


# ---- 90 days after the review ------------------------------------------------------------


async def test_a_picture_is_deleted_90_days_after_its_claim_is_reviewed(
    client: httpx.AsyncClient, staff: Account, storage: FakeSupabase
):
    event_id = await LAN.create(client)
    claims = [await new_claim(client, event_id) for _ in range(2)]
    # The other one is rejected with it.
    await approved(client, claims[0][0], staff)
    pictures = {picture_of(*claim) for claim in claims}

    for claim_id, _ in claims:
        await backdate_claim(claim_id, days=89)
    await sweep_once()
    assert set(storage.files) == pictures

    for claim_id, _ in claims:
        await backdate_claim(claim_id, days=2)
    before = [await claim_in(client, staff, claim_id, "reviewed") for claim_id, _ in claims]
    assert [claim["hasProof"] for claim in before] == [True, True]
    await sweep_once()

    assert storage.files == {}
    after = [await claim_in(client, staff, claim_id, "reviewed") for claim_id, _ in claims]
    assert after == [claim | {"hasProof": False} for claim in before]
    assert_refused(
        await client.get(f"{CLAIMS}/{claims[0][0]}/proof", headers=staff.headers),
        404,
        "This claim's proof picture was deleted.",
    )


async def test_the_picture_of_a_waiting_claim_is_kept_however_old_it_is(
    client: httpx.AsyncClient, staff: Account, storage: FakeSupabase
):
    claim_id, host = await new_claim(client, await LAN.create(client))
    await backdate_claim(claim_id, days=1000)

    await sweep_once()

    assert set(storage.files) == {picture_of(claim_id, host)}
    assert (await claim_in(client, staff, claim_id))["hasProof"] is True


async def test_a_picture_storage_couldnt_delete_is_tried_again_by_a_later_sweep(
    client: httpx.AsyncClient, staff: Account, storage: FakeSupabase
):
    claim_id, host = await new_claim(client, await LAN.create(client))
    await approved(client, claim_id, staff)
    await backdate_claim(claim_id, days=91)
    storage.is_down = True

    await sweep_once()

    # Staff aren't told it's gone while it isn't.
    assert set(storage.files) == {picture_of(claim_id, host)}
    assert (await claim_in(client, staff, claim_id, "reviewed"))["hasProof"] is True
    storage.is_down = False
    await sweep_once()
    assert storage.files == {}
    assert (await claim_in(client, staff, claim_id, "reviewed"))["hasProof"] is False


# ---- when the event goes -----------------------------------------------------------------


async def claimed_lan(client: httpx.AsyncClient, staff: Account) -> tuple[Lan, Account]:
    """A LAN at LAN_PAGE that two hosts claimed, and the one who got it."""

    lan = await create_lan(path="/friday-cup")
    claim_id, owner = await new_claim(client, lan.event_id)
    await new_claim(client, lan.event_id)
    await approved(client, claim_id, staff)
    return lan, owner


@every_ending
async def test_the_pictures_of_every_claim_on_a_deleted_event_go_with_it(
    client: httpx.AsyncClient, staff: Account, storage: FakeSupabase, end: End
):
    lan, owner = await claimed_lan(client, staff)
    kept_id, kept_host = await new_claim(client, await LAN.create(client))
    assert len(storage.files) == 3

    assert (await end(client, owner, lan)).is_success

    assert (await client.get(LAN_PAGE)).status_code == 404
    assert set(storage.files) == {picture_of(kept_id, kept_host)}


@every_ending
async def test_an_event_is_deleted_even_if_its_claims_pictures_cant_be(
    client: httpx.AsyncClient,
    staff: Account,
    storage: FakeSupabase,
    caplog: pytest.LogCaptureFixture,
    end: End,
):
    lan, owner = await claimed_lan(client, staff)
    storage.is_down = True

    assert (await end(client, owner, lan)).is_success

    assert (await client.get(LAN_PAGE)).status_code == 404
    assert "from event_proof_images" in caplog.text


async def test_the_pictures_of_claims_on_a_deleted_league_parent_go_with_it(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    staff = await create_staff()
    parent_id = (await new_league_parent(client, staff))["id"]
    await new_claim(client, parent_id)
    assert len(storage.files) == 1

    assert (await delete_league_parent(client, staff, parent_id)).status_code == 204

    assert storage.files == {}


# ---- when the claimant goes --------------------------------------------------------------


async def test_the_pictures_of_a_deleted_accounts_claims_go_with_it(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    host = await create_account("host")
    event_id = await LAN.create(client)
    for claimed in (event_id, await WAGER.create(client)):
        await filed_claim(client, claimed, host)
    kept_id, kept_host = await new_claim(client, event_id)

    assert (await leave(client, host)).status_code == 204

    assert set(storage.files) == {picture_of(kept_id, kept_host)}


async def test_they_go_even_if_the_accounts_login_cant_be_deleted_yet(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    # The claims are already gone, so they'd stay if the host never tries again.
    _, host = await new_claim(client, await LAN.create(client))
    storage.logins_are_stuck = True

    assert_refused(
        await leave(client, host),
        500,
        "Could not finish deleting your account. Please try again.",
    )

    assert storage.files == {}


async def test_a_claim_filed_while_its_account_is_being_deleted_leaves_no_picture(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    host, event_id = await create_account("host"), await LAN.create(client)
    await start_draft(client, host)

    # Deleting the account has looked for its pictures by the time it gets to its drafts.
    async with rows_held(select(EventDrafts).where(EventDrafts.user_id == host.id)):
        leaving = asyncio.create_task(leave(client, host))
        await requests_waiting(1)
        filing = asyncio.create_task(file_claim(client, event_id, host))
        await requests_waiting(2)

    assert (await leaving).status_code == 204
    assert_refused(
        await filing, 403, "Only host accounts can claim events. Make a host profile first."
    )
    assert storage.files == {}
