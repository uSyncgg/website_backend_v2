import asyncio
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core import clock
from app.models.host_data import Events, LeagueParentEvents
from tests.support.accounts import Account, create_account, create_staff, set_verified
from tests.support.audit_log import logged_details
from tests.support.claim_review import (
    CLAIMS,
    LAN,
    LEAGUE_PARENT,
    approve,
    approved,
    claim_in,
    claims_page,
    filed_claim,
    new_claim,
)
from tests.support.event_claims import claim_page
from tests.support.fake_resend import FakeResend
from tests.support.fake_supabase import FakeSupabase
from tests.support.league_parents import delete_league_parent
from tests.support.listings import autumn_league
from tests.support.locks import requests_waiting, rows_held
from tests.support.notifications import notifications
from tests.support.own_listings import own_listed
from tests.support.responses import assert_refused, json_object
from tests.support.staff_listings import edit_listing
from tests.support.whole_events import DAY

# An Event Claim on a League Parent, which also covers its divisions that nobody owns. What every
# claim has in common is in test_claims_tab and test_approving_event_claims.

CHANGED = "This league's divisions have changed since you opened the claim. Check them again."


@pytest.fixture(autouse=True)
def outside(storage: FakeSupabase, fake_resend: FakeResend) -> None:
    """Every claim has a picture, and uSync is emailed about it."""


@pytest.fixture
async def parent(client: httpx.AsyncClient) -> uuid.UUID:
    """A League Parent called Frag Fest with no owner."""

    created = await LEAGUE_PARENT.create(client)
    assert isinstance(created, uuid.UUID)
    return created


async def division(name: str, **fields: Any) -> uuid.UUID:
    return await autumn_league(name=name, path=f"/{name.lower()}", group="Frag Fest", **fields)


async def is_owned(client: httpx.AsyncClient, event_id: uuid.UUID) -> bool:
    owned: bool = (await claim_page(client, event_id, await create_account("host")))["owned"]
    return owned


async def shown_divisions(
    client: httpx.AsyncClient, staff: Account, claim_id: str
) -> list[dict[str, Any]]:
    divisions: list[dict[str, Any]] = (await claim_in(client, staff, claim_id))["divisions"]
    return divisions


# ---- claiming ----------------------------------------------------------------------------


async def test_a_league_parents_page_has_what_its_claim_link_needs(
    client: httpx.AsyncClient, parent: uuid.UUID
):
    page = json_object(await client.get(LEAGUE_PARENT.page))

    assert (page["event_id"], page["has_owner"]) == (str(parent), False)
    claimed = await claim_page(client, page["event_id"], await create_account("host"))
    assert (claimed["name"], claimed["owned"]) == ("Frag Fest", False)


# ---- the divisions staff see -------------------------------------------------------------


async def test_staff_see_which_divisions_come_with_it_and_which_have_an_owner(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    gold = await division("Gold")
    await division("Silver", owner=await create_account("host"))
    await division(
        "Bronze",
        starts_at=clock.now() - 400 * DAY,
        end_date=(clock.now() - 399 * DAY).date(),
        timezone="America/New_York",
    )
    await division("Cancelled", cancelled_at=clock.now(), cancel_reason="admin")
    await autumn_league(name="Unrelated")
    claim_id, _ = await new_claim(client, parent)

    bronze, shown_gold, silver = await shown_divisions(client, staff, claim_id)

    assert shown_gold == {
        "listing": {
            "eventId": str(gold),
            "name": "Gold",
            "kind": "league",
            "path": "/games/halo/leagues/gold",
            "verified": False,
        },
        "hasOwner": False,
        "claimedByOthers": False,
        "losesBadge": False,
        "losesHeaderImage": False,
    }
    assert (bronze["listing"]["name"], bronze["hasOwner"]) == ("Bronze", False)
    assert (silver["listing"]["name"], silver["hasOwner"]) == ("Silver", True)


async def test_a_division_another_host_is_claiming_is_flagged_and_its_claims_can_be_opened(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    gold, silver = await division("Gold"), await division("Silver")
    claim_id, host = await new_claim(client, parent)
    others_claim, _ = await new_claim(client, gold)
    await filed_claim(client, silver, host)

    shown = await shown_divisions(client, staff, claim_id)

    assert [(each["listing"]["name"], each["claimedByOthers"]) for each in shown] == [
        ("Gold", True),
        # Only their own.
        ("Silver", False),
    ]
    [listed] = (await claims_page(client, staff, listing=str(gold)))["listings"]
    assert [claim["id"] for claim in listed["claims"]] == [others_claim]


async def test_the_reviewed_claims_on_one_listing_can_be_opened(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    claim_id, _ = await new_claim(client, parent)
    elsewhere, _ = await new_claim(client, await LAN.create(client))
    await approved(client, claim_id, staff)
    await approved(client, elsewhere, staff)

    page = await claims_page(client, staff, "reviewed", listing=str(parent))

    assert [each["claims"][0]["id"] for each in page["listings"]] == [claim_id]


async def test_each_division_says_what_an_unverified_host_would_cost_it(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    await division("Gold", verified=True, header_img="header.webp")
    await division("Plain", header_img="header.webp")
    await division("Silver", verified=True)
    await division("Taken", verified=True, owner=await create_account("host"))
    unverified, _ = await new_claim(client, parent)
    verified, verified_host = await new_claim(client, parent)
    await set_verified(verified_host)

    async def losses(claim_id: str) -> dict[str, tuple[bool, bool]]:
        return {
            each["listing"]["name"]: (each["losesBadge"], each["losesHeaderImage"])
            for each in await shown_divisions(client, staff, claim_id)
        }

    assert await losses(unverified) == {
        "Gold": (True, True),
        "Plain": (False, False),
        "Silver": (True, False),
        "Taken": (False, False),
    }
    assert set((await losses(verified)).values()) == {(False, False)}


# ---- approving ---------------------------------------------------------------------------


async def test_one_approval_gives_the_parent_and_the_included_divisions(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    gold, silver = await division("Gold"), await division("Silver")
    owner = await create_account("host")
    taken = await division("Taken", owner=owner)
    claim_id, host = await new_claim(client, parent)

    response = await approve(client, claim_id, staff, included=[gold], left_out=[silver])

    assert response.status_code == 204, response.text
    assert await is_owned(client, parent)
    assert [event["id"] for event in await own_listed(client, host)] == [str(gold)]
    for path in ("frag-fest", "gold"):
        page = json_object(await client.get(f"/events/leagues/Halo/{path}/information"))
        assert page["host"]["username"] == host.username
    assert not await is_owned(client, silver)
    assert [event["id"] for event in await own_listed(client, owner)] == [str(taken)]


async def test_the_audit_log_says_which_divisions_were_given_and_left_out(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    gold, silver = await division("Gold"), await division("Silver")
    claim_id, host = await new_claim(client, parent)

    await approve(client, claim_id, staff, included=[gold], left_out=[silver])

    assert await logged_details("event_claim_approve", staff) == {
        "claim_id": claim_id,
        "event_id": str(parent),
        "event_name": "Frag Fest",
        "account_id": str(host.id),
        "note": None,
        "divisions": str(gold),
        "divisions_left_out": str(silver),
    }


async def test_the_host_is_told_once_and_to_contact_usync_to_change_the_parent(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend, parent: uuid.UUID
):
    divisions = [await division("Gold"), await division("Silver")]
    claim_id, host = await new_claim(client, parent)

    await approve(client, claim_id, staff, included=divisions)

    [told] = (await client.get("/notifications", headers=host.headers)).json()
    assert told["data"] == {
        "event_id": str(parent),
        "event_name": "Frag Fest",
        "event_path": "/games/halo/leagues/frag-fest",
        "contact_to_change": True,
    }
    [email] = [email for email in fake_resend.emails if email["to"] == [host.email]]
    assert "To change its details, contact us" in email["html"]


async def test_other_hosts_claims_lose_unless_their_division_was_left_out(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    gold, silver = await division("Gold"), await division("Silver")
    claim_id, _ = await new_claim(client, parent)
    on_parent, parent_loser = await new_claim(client, parent)
    on_gold, gold_loser = await new_claim(client, gold)
    on_silver, _ = await new_claim(client, silver)

    await approve(client, claim_id, staff, included=[gold], left_out=[silver])

    for lost, loser, name in (
        (on_parent, parent_loser, "Frag Fest"),
        (on_gold, gold_loser, "Gold"),
    ):
        assert (await claim_in(client, staff, lost, "reviewed"))["status"] == "rejected"
        told = await notifications(client, loser)
        assert told["event_claim_rejected"]["event_name"] == name
    assert (await claim_in(client, staff, on_silver))["status"] == "pending"


async def test_the_hosts_own_claim_on_an_included_division_is_settled_with_it(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    gold = await division("Gold")
    claim_id, host = await new_claim(client, parent)
    own_claim = await filed_claim(client, gold, host)

    await approve(client, claim_id, staff, included=[gold])

    settled = await claim_in(client, staff, own_claim, "reviewed")
    assert (settled["status"], settled["staffNote"]) == (
        "approved",
        "Approved with this host's claim on Frag Fest.",
    )
    # Told of the parent, and not that they lost to another host.
    assert list(await notifications(client, host)) == ["event_claim_approved"]


# ---- a list that changed -----------------------------------------------------------------


async def assert_changed(
    client: httpx.AsyncClient, response: httpx.Response, parent: uuid.UUID
) -> None:
    assert_refused(response, 409, CHANGED)
    assert not await is_owned(client, parent)


async def test_a_division_added_since_staff_saw_the_list(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    gold = await division("Gold")
    claim_id, _ = await new_claim(client, parent)
    silver = await division("Silver")

    await assert_changed(client, await approve(client, claim_id, staff, included=[gold]), parent)
    # Nor if it shows no divisions at all.
    await assert_changed(client, await approve(client, claim_id, staff), parent)

    response = await approve(client, claim_id, staff, included=[gold, silver])
    assert response.status_code == 204, response.text


@pytest.mark.parametrize("was_left_out", [False, True])
async def test_a_division_that_got_an_owner_since(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID, was_left_out: bool
):
    gold, silver = await division("Gold"), await division("Silver")
    claim_id, _ = await new_claim(client, parent)
    on_silver, owner = await new_claim(client, silver)
    await approved(client, on_silver, staff)

    response = (
        await approve(client, claim_id, staff, included=[gold], left_out=[silver])
        if was_left_out
        else await approve(client, claim_id, staff, included=[gold, silver])
    )

    await assert_changed(client, response, parent)
    assert [event["id"] for event in await own_listed(client, owner)] == [str(silver)]


async def test_something_that_isnt_its_division_cant_be_given_with_it(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    unrelated = await autumn_league()
    claim_id, _ = await new_claim(client, parent)
    lan_claim, _ = await new_claim(client, lan := await LAN.create(client))

    for claim, listing in ((claim_id, parent), (lan_claim, lan)):
        refused = await approve(client, claim, staff, included=[unrelated])
        assert_refused(refused, 409, CHANGED)
        assert not await is_owned(client, uuid.UUID(str(listing)))
    assert not await is_owned(client, unrelated)


async def test_a_division_both_included_and_left_out_is_refused(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    gold = await division("Gold")
    claim_id, _ = await new_claim(client, parent)

    response = await approve(client, claim_id, staff, included=[gold], left_out=[gold])

    await assert_changed(client, response, parent)


# ---- at the same time --------------------------------------------------------------------


@pytest.mark.parametrize("first", ["join", "approve"])
async def test_a_league_joining_meanwhile_is_never_missed(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID, first: str
):
    gold, joining = await division("Gold"), await autumn_league()
    claim_id, _ = await new_claim(client, parent)
    other_staff = await create_staff()

    def start(what: str) -> asyncio.Task[httpx.Response]:
        return asyncio.create_task(
            approve(client, claim_id, staff, included=[gold])
            if what == "approve"
            else edit_listing(client, other_staff, joining, leagueParent=str(parent))
        )

    async with rows_held(select(LeagueParentEvents).where(LeagueParentEvents.id == parent)):
        started = start(first)
        await requests_waiting(1)
        then = start("approve" if first == "join" else "join")
        await requests_waiting(2)
    outcomes = {first: await started, "then": await then}

    assert outcomes[first].is_success, outcomes[first].text
    if first == "join":
        await assert_changed(client, outcomes["then"], parent)
    else:
        assert outcomes["then"].is_success, outcomes["then"].text


@pytest.mark.parametrize("first", ["parent", "division"])
async def test_a_division_claimed_twice_at_once_gets_one_owner(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID, first: str
):
    gold = await division("Gold")
    on_parent, parent_host = await new_claim(client, parent)
    on_gold, gold_host = await new_claim(client, gold)
    other_staff = await create_staff()

    def start(what: str) -> asyncio.Task[httpx.Response]:
        return asyncio.create_task(
            approve(client, on_parent, staff, included=[gold])
            if what == "parent"
            else approve(client, on_gold, other_staff)
        )

    async with rows_held(select(Events).where(Events.id.in_([parent, gold]))):
        started = start(first)
        await requests_waiting(1)
        then = start("division" if first == "parent" else "parent")
        await requests_waiting(2)
    statuses = [(await started).status_code, (await then).status_code]

    # Whichever locks Gold first wins: one waiting on the parent doesn't have it yet.
    assert sorted(statuses) == [204, 409]
    owned = [len(await own_listed(client, host)) for host in (parent_host, gold_host)]
    assert sorted(owned) == [0, 1]


async def test_deleting_the_parent_during_an_approval_waits_for_it(
    client: httpx.AsyncClient, staff: Account, parent: uuid.UUID
):
    claim_id, _ = await new_claim(client, parent)
    other_staff = await create_staff()

    async with rows_held(select(Events).where(Events.id == parent)):
        approving = asyncio.create_task(approve(client, claim_id, staff))
        await requests_waiting(1)
        deleting = asyncio.create_task(delete_league_parent(client, other_staff, parent))
        await requests_waiting(2)
    responses = [await approving, await deleting]

    assert [response.status_code for response in responses] == [204, 204]
    gone = await client.get(f"{CLAIMS}/{claim_id}/proof", headers=staff.headers)
    assert_refused(gone, 404, "This claim is gone. Its account or its listing was deleted.")
