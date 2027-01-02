import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from sqlalchemy import Select, select

from app.core.db import AsyncSessionLocal
from app.models.host_data import Events, LeagueParentEvents
from app.models.users import UsersParent
from tests.support.accounts import (
    Account,
    add_player_profile,
    create_account,
    create_staff,
    make_staff,
)
from tests.support.claim_review import (
    LEAGUE_PARENT,
    approve,
    approved,
    claim_in,
    filed_claim,
    new_claim,
    undo,
)
from tests.support.fake_resend import FakeResend
from tests.support.fake_supabase import FakeSupabase
from tests.support.league_parents import delete_league_parent
from tests.support.listings import autumn_league
from tests.support.locks import requests_waiting, rows_held
from tests.support.notifications import notifications
from tests.support.own_listings import own_listed
from tests.support.profile_events import profile_events
from tests.support.responses import assert_refused, json_object
from tests.support.staff_listings import (
    STAFF_LEAGUE,
    edit_listing,
    league_page,
    post_listing,
    posted_league,
)

# A League Division uSync staff post under a League Parent, or move into one, is the parent's owner's
# from then on. What comes with the claim itself is in test_claiming_league_parents.


@pytest.fixture(autouse=True)
def outside(storage: FakeSupabase, fake_resend: FakeResend) -> None:
    """Every claim has a picture, and hosts are emailed about theirs."""


@dataclass(frozen=True)
class OwnedParent:
    """A League Parent called Frag Fest. ::param claim_id what made the host its owner"""

    id: uuid.UUID
    host: Account
    claim_id: uuid.UUID


async def unowned_parent(client: httpx.AsyncClient) -> uuid.UUID:
    return uuid.UUID(str(await LEAGUE_PARENT.create(client)))


@pytest.fixture
async def parent(client: httpx.AsyncClient, staff: Account) -> OwnedParent:
    parent_id = await unowned_parent(client)
    claim_id, host = await new_claim(client, parent_id)
    await approved(client, claim_id, staff)
    return OwnedParent(parent_id, host, uuid.UUID(claim_id))


async def assert_hosted_by(client: httpx.AsyncClient, host: Account | None) -> None:
    """Whether the Autumn League is this host's, on its page and on their dashboard."""

    page = await league_page(client)
    assert page["has_owner"] is (host is not None)
    assert (page["host"] or {}).get("username") == (host.username if host else None)
    if host is not None:
        assert [event["id"] for event in await own_listed(client, host)] == [page["event_id"]]


async def claim_it_came_from(event_id: object) -> uuid.UUID | None:
    async with AsyncSessionLocal() as db:
        return (await db.get_one(Events, event_id)).approved_claim_id


def id_of(joined: httpx.Response) -> uuid.UUID:
    """The league's, from a post's 201 or an edit's 200."""

    assert joined.is_success, joined.text
    return uuid.UUID(joined.json()["id"])


# Ways for the Autumn League to join a parent, each ready to send as one request.
type Join = Callable[[uuid.UUID], Awaitable[httpx.Response]]


@pytest.fixture(params=["posted", "moved in"])
async def join(request: pytest.FixtureRequest, client: httpx.AsyncClient) -> Join:
    other_staff = await create_staff()
    if request.param == "posted":
        return lambda parent_id: post_listing(
            client, other_staff, STAFF_LEAGUE | {"leagueParent": str(parent_id)}
        )
    league = await autumn_league()
    return lambda parent_id: edit_listing(client, other_staff, league, leagueParent=str(parent_id))


type Leave = Callable[[], Awaitable[httpx.Response]]


# ---- whose it is -------------------------------------------------------------------------


async def test_a_division_that_joins_an_owned_parent_is_its_owners(
    client: httpx.AsyncClient, parent: OwnedParent, join: Join
):
    joined = id_of(await join(parent.id))

    await assert_hosted_by(client, parent.host)
    assert await claim_it_came_from(joined) == parent.claim_id
    edited = await edit_listing(client, parent.host, joined, region="Europe")
    assert edited.is_success, edited.text


async def test_a_division_that_joins_a_parent_nobody_owns_has_no_owner(
    client: httpx.AsyncClient, join: Join
):
    joined = id_of(await join(await unowned_parent(client)))

    await assert_hosted_by(client, None)
    assert await claim_it_came_from(joined) is None


OWN_PARENT = "You own this league parent, so the league would become yours. Ask another staff member to add it."


@pytest.mark.parametrize("posted", [True, False], ids=["posted", "moved in"])
async def test_staff_cant_make_a_league_theirs_by_adding_it_to_their_own_parent(
    client: httpx.AsyncClient, staff: Account, parent: OwnedParent, posted: bool
):
    await make_staff(parent.host)
    league = None if posted else await autumn_league()

    refused = (
        await post_listing(client, parent.host, STAFF_LEAGUE | {"leagueParent": str(parent.id)})
        if league is None
        else await edit_listing(client, parent.host, league, leagueParent=str(parent.id))
    )

    assert_refused(refused, 403, OWN_PARENT)
    assert json_object(await client.get(LEAGUE_PARENT.page))["leagues"] == []
    if league is not None:
        await assert_hosted_by(client, None)
        # Another staff member still can.
        json_object(await edit_listing(client, staff, league, leagueParent=str(parent.id)))
        await assert_hosted_by(client, parent.host)


async def test_staff_can_move_a_league_that_has_an_owner_into_their_own_parent(
    client: httpx.AsyncClient, parent: OwnedParent
):
    await make_staff(parent.host)
    owner = await create_account("host")
    league = await autumn_league(owner=owner, host_profile_id=owner.profile_id)

    json_object(await edit_listing(client, parent.host, league, leagueParent=str(parent.id)))

    await assert_hosted_by(client, owner)


async def test_staff_can_edit_a_division_their_own_parent_already_has(
    client: httpx.AsyncClient, staff: Account
):
    parent_id, league = await unowned_parent(client), await autumn_league(group="Frag Fest")
    claim_id, host = await new_claim(client, parent_id)
    await approve(client, claim_id, staff, included=[], left_out=[league])
    await make_staff(host)

    json_object(
        await edit_listing(client, host, league, leagueParent=str(parent_id), region="Europe")
    )

    await assert_hosted_by(client, None)


async def test_it_shows_where_the_owners_other_listed_events_do(
    client: httpx.AsyncClient, staff: Account, parent: OwnedParent
):
    json_object(
        await edit_listing(client, staff, await autumn_league(), leagueParent=str(parent.id))
    )

    assert [event["name"] for event in await own_listed(client, parent.host)] == ["Autumn League"]
    # A profile has a current division under its parent, which has the same host.
    on_profile = await profile_events(client, parent.host.profile_public_id)
    assert [event["name"] for event in on_profile] == ["Frag Fest"]
    parents_page = json_object(await client.get(LEAGUE_PARENT.page))
    assert [league["name"] for league in parents_page["leagues"]] == ["Autumn League"]


async def test_a_division_with_an_owner_keeps_it(
    client: httpx.AsyncClient, staff: Account, parent: OwnedParent
):
    owner = await create_account("host")
    league = await autumn_league(owner=owner, host_profile_id=owner.profile_id)

    json_object(await edit_listing(client, staff, league, leagueParent=str(parent.id)))

    await assert_hosted_by(client, owner)
    assert await claim_it_came_from(league) is None


async def test_leaving_a_parent_doesnt_change_the_owner(
    client: httpx.AsyncClient, staff: Account, parent: OwnedParent
):
    league = await posted_league(client, staff, leagueParent=str(parent.id))

    json_object(await edit_listing(client, staff, league["id"], leagueParent=None))

    assert (await league_page(client))["group"] is None
    await assert_hosted_by(client, parent.host)
    assert await claim_it_came_from(uuid.UUID(league["id"])) == parent.claim_id


async def test_a_parent_stays_while_a_league_that_left_it_is_the_owners_through_its_claim(
    client: httpx.AsyncClient, staff: Account, parent: OwnedParent
):
    league = await posted_league(client, staff, leagueParent=str(parent.id))
    json_object(await edit_listing(client, staff, league["id"], leagueParent=None))

    assert_refused(
        await delete_league_parent(client, staff, parent.id),
        409,
        "This league parent's host also owns Autumn League through their claim on it. Undo that claim "
        "on the Claims tab first, or there would be no way to take that back.",
    )

    undoing = await undo(client, parent.claim_id, staff, included=[league["id"]])
    assert undoing.status_code == 204, undoing.text
    await assert_hosted_by(client, None)
    assert (await delete_league_parent(client, staff, parent.id)).status_code == 204


async def test_a_parent_whose_claim_covers_nothing_else_can_be_deleted(
    client: httpx.AsyncClient, staff: Account, parent: OwnedParent
):
    assert (await delete_league_parent(client, staff, parent.id)).status_code == 204


async def test_editing_a_division_left_out_of_the_claim_doesnt_give_it_away(
    client: httpx.AsyncClient, staff: Account
):
    parent_id = await unowned_parent(client)
    league = await autumn_league(group="Frag Fest")
    claim_id, _ = await new_claim(client, parent_id)
    await approve(client, claim_id, staff, included=[], left_out=[league])

    json_object(
        await edit_listing(client, staff, league, leagueParent=str(parent_id), region="Europe")
    )

    await assert_hosted_by(client, None)


# ---- the claims waiting on it --------------------------------------------------------------


async def test_claims_waiting_on_a_division_thats_moved_in_are_rejected(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend, parent: OwnedParent
):
    league = await autumn_league()
    claim_id, loser = await new_claim(client, league)

    json_object(await edit_listing(client, staff, league, leagueParent=str(parent.id)))

    reason = (
        "uSync staff moved it into Frag Fest, which has another host on uSync. If you think that's"
        " a mistake, contact us at contact@usync.gg."
    )
    rejected = await claim_in(client, staff, claim_id, "reviewed")
    assert (rejected["status"], rejected["reasonForHost"]) == ("rejected", reason)
    told = await notifications(client, loser)
    assert told["event_claim_rejected"]["reason"] == reason
    assert told["event_claim_rejected"]["event_name"] == "Autumn League"
    [email] = [email for email in fake_resend.emails if email["to"] == [loser.email]]
    assert email["subject"] == "Your claim for Autumn League wasn't approved"


async def test_the_owners_own_claim_on_it_is_approved(
    client: httpx.AsyncClient, staff: Account, fake_resend: FakeResend, parent: OwnedParent
):
    league = await autumn_league()
    own_claim = await filed_claim(client, league, parent.host)
    fake_resend.emails.clear()

    json_object(await edit_listing(client, staff, league, leagueParent=str(parent.id)))

    settled = await claim_in(client, staff, own_claim, "reviewed")
    assert (settled["status"], settled["staffNote"]) == (
        "approved",
        "Approved by moving it into Frag Fest, which this host owns.",
    )
    listed = (await client.get("/notifications", headers=parent.host.headers)).json()
    assert [(told["type"], told["data"]["event_name"]) for told in listed] == [
        ("event_claim_approved", "Autumn League"),
        ("event_claim_approved", "Frag Fest"),
    ]
    [email] = fake_resend.emails
    assert email["subject"] == "You now own Autumn League on uSync"
    # The same claim as the other divisions, so they can be taken back together.
    assert await claim_it_came_from(league) == parent.claim_id


async def test_claims_keep_waiting_if_the_parent_has_no_owner(
    client: httpx.AsyncClient, staff: Account
):
    league = await autumn_league()
    claim_id, _ = await new_claim(client, league)

    json_object(
        await edit_listing(client, staff, league, leagueParent=str(await unowned_parent(client)))
    )

    assert (await claim_in(client, staff, claim_id))["status"] == "pending"


# ---- at the same time ----------------------------------------------------------------------


@pytest.fixture(params=["account", "host profile"])
async def leave(
    request: pytest.FixtureRequest, client: httpx.AsyncClient, parent: OwnedParent
) -> Leave:
    """The parent's owner deletes what it belongs to."""

    await add_player_profile(parent.host)
    path = "/users/me" if request.param == "account" else "/users/me/profiles/host"
    return lambda: client.delete(path, headers=parent.host.headers)


async def in_turn(
    held: Select[Any],
    first: Callable[[], Awaitable[httpx.Response]],
    then: Callable[[], Awaitable[httpx.Response]],
) -> tuple[httpx.Response, httpx.Response]:
    """
    Two requests that are both running before either can finish.

    ::param held rows that `first` waits for
    """

    async with rows_held(held):
        started = asyncio.ensure_future(first())
        await requests_waiting(1)
        second = asyncio.ensure_future(then())
        await requests_waiting(2)
    return await started, await second


def row_of(parent_id: uuid.UUID) -> Select[tuple[LeagueParentEvents]]:
    return select(LeagueParentEvents).where(LeagueParentEvents.id == parent_id)


async def test_a_parent_losing_its_owner_first_leaves_the_division_with_none(
    client: httpx.AsyncClient, parent: OwnedParent, join: Join, leave: Leave
):
    account = select(UsersParent).where(UsersParent.id == parent.host.id)

    left, joined = await in_turn(account, leave, lambda: join(parent.id))

    assert left.is_success, left.text
    event_id = id_of(joined)
    await assert_hosted_by(client, None)
    assert await claim_it_came_from(event_id) is None


async def test_an_owner_cant_leave_behind_a_division_that_joins_first(
    client: httpx.AsyncClient, parent: OwnedParent, join: Join, leave: Leave
):
    joined, left = await in_turn(row_of(parent.id), lambda: join(parent.id), leave)

    event_id = id_of(joined)
    assert_refused(
        left,
        409,
        "You're hosting events that haven't finished: Autumn League. Finish or cancel them first.",
    )
    await assert_hosted_by(client, parent.host)
    assert await claim_it_came_from(event_id) == parent.claim_id


async def test_a_division_joining_during_an_approval_is_the_new_owners(
    client: httpx.AsyncClient, staff: Account, join: Join
):
    parent_id = await unowned_parent(client)
    claim_id, host = await new_claim(client, parent_id)

    approval, joined = await in_turn(
        row_of(parent_id), lambda: approve(client, claim_id, staff), lambda: join(parent_id)
    )

    assert approval.status_code == 204, approval.text
    event_id = id_of(joined)
    await assert_hosted_by(client, host)
    assert await claim_it_came_from(event_id) == uuid.UUID(claim_id)


async def test_an_approval_after_a_division_joins_is_refused_and_gives_nothing(
    client: httpx.AsyncClient, staff: Account, join: Join
):
    parent_id = await unowned_parent(client)
    claim_id, _ = await new_claim(client, parent_id)

    joined, approval = await in_turn(
        row_of(parent_id), lambda: join(parent_id), lambda: approve(client, claim_id, staff)
    )

    id_of(joined)
    assert_refused(
        approval,
        409,
        "This league's divisions have changed since you opened the claim. Check them again.",
    )
    await assert_hosted_by(client, None)
