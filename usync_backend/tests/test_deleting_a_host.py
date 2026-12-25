import asyncio
from datetime import timedelta
from typing import Literal

import httpx
import pytest
from sqlalchemy import select

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.admin import Admins
from app.models.host_data import Events
from app.models.users import UsersParent
from tests.support.accounts import Account, add_player_profile, create_account, create_staff
from tests.support.completed_events import complete_event
from tests.support.event_drafts import LISTED_LAN, draft_ids, publish_draft, start_draft
from tests.support.fake_stripe import FakeStripe
from tests.support.fake_supabase import FakeSupabase
from tests.support.hosted_events import (
    HostedEvent,
    add_entries,
    cancel_as_host,
    create_event,
    event_page,
    give_to,
    live_event,
)
from tests.support.listed_brackets import create_bracket
from tests.support.listings import create_league
from tests.support.locks import requests_waiting, rows_held
from tests.support.outside_services import OutsideServices
from tests.support.passes import Lan, add_tier, create_lan, order_up_to_payment, order_with_status
from tests.support.responses import json_list, json_object
from tests.support.whole_events import (
    DAY,
    cancel,
    lan_stage,
    lan_starting,
    staff_cancel,
)

# What becomes of a host's events when they delete their account or host profile. The same happens
# either way. Which events an owner can delete themselves is in test_deleting_events.

type Leaving = Literal["profile", "account"]
either_way = pytest.mark.parametrize("leaving", ["profile", "account"])


@pytest.fixture(autouse=True)
def supabase_accepts_deletes(outside_services: OutsideServices) -> None:
    outside_services.allow("supabase.invalid", FakeSupabase())


async def create_host() -> Account:
    """With a player profile too, as an account's only one can't be deleted."""

    host = await create_account("host")
    await add_player_profile(host)
    return host


async def leave(client: httpx.AsyncClient, host: Account, leaving: Leaving) -> httpx.Response:
    path = "/users/me/profiles/host" if leaving == "profile" else "/users/me"
    return await client.delete(path, headers=host.headers)


async def left(client: httpx.AsyncClient, host: Account, leaving: Leaving) -> None:
    deleted = await leave(client, host, leaving)
    assert deleted.is_success, deleted.text


async def has_owner(client: httpx.AsyncClient, event_id: object) -> bool:
    """Whether another host is told the listed event is taken when they go to claim it."""

    other_host = await create_account("host")
    page = json_object(
        await client.get(f"/host/event-claims/events/{event_id}", headers=other_host.headers)
    )
    owned: bool = page["owned"]
    return owned


# ---- what has to finish first ------------------------------------------------------------


@either_way
@pytest.mark.parametrize("starts_in", [DAY, -DAY], ids=["upcoming", "underway"])
async def test_a_host_cant_leave_a_listed_event_that_isnt_over(
    client: httpx.AsyncClient, leaving: Leaving, starts_in: timedelta
):
    host = await create_host()
    lan = await lan_starting(starts_in, days=3, host=host, name="Frag Fest")

    refused = await leave(client, host, leaving)

    assert (refused.status_code, refused.json()["detail"]) == (
        409,
        "You're hosting events that haven't finished: Frag Fest. Finish or cancel them first.",
    )
    assert await has_owner(client, lan.event_id) is True


async def test_every_unfinished_event_is_named_listed_or_hosted(client: httpx.AsyncClient):
    event = await create_event(name="Hosted Cup")
    await create_lan(host=event.host, name="Frag Fest")
    # Claimed, so it shows no host profile.
    await create_league(
        owner=event.host,
        name="Autumn League",
        path="/autumn-league",
        game="Halo",
        url="https://example.com",
        team_size="4v4",
        seasonality="Fall",
        region="NA",
    )

    refused = await leave(client, event.host, "account")

    assert refused.status_code == 409, refused.text
    for name in ("Hosted Cup", "Frag Fest", "Autumn League"):
        assert name in refused.json()["detail"]


async def test_a_profile_can_go_from_an_event_another_account_owns(client: httpx.AsyncClient):
    event, owner = await create_event(), await create_account("host")
    await add_player_profile(event.host)
    await give_to(event, owner)

    await left(client, event.host, "profile")

    page = await event_page(client, event, owner)
    assert (page["stage"], page["hostProfile"], page["isEventOwner"]) == (
        "registration",
        None,
        True,
    )


async def test_deleting_another_profile_leaves_the_hosts_events_alone(client: httpx.AsyncClient):
    host = await create_host()
    lan = await create_lan(host=host)

    deleted = await client.delete("/users/me/profiles/player", headers=host.headers)

    assert deleted.status_code == 200, deleted.text
    assert await has_owner(client, lan.event_id) is True


# ---- what stays --------------------------------------------------------------------------


async def status_of(client: httpx.AsyncClient, event: Lan | HostedEvent) -> int:
    path = (
        f"/events/lans/{event.slug}/information"
        if isinstance(event, Lan)
        else f"/brackets/{event.public_id}"
    )
    return (await client.get(path)).status_code


async def assert_ownerless(client: httpx.AsyncClient, event: HostedEvent) -> None:
    """The event is up without a host, and its old owner no longer runs it."""

    page = await event_page(client, event, event.host)
    assert (page["hostProfile"], page["isEventOwner"]) == (None, False)


@either_way
async def test_a_completed_free_event_stays_with_its_bracket_and_standings(
    client: httpx.AsyncClient, leaving: Leaving
):
    event = await create_event()
    await add_player_profile(event.host)
    entries = await add_entries(event, 2)
    await complete_event(event, entries)
    before = await event_page(client, event)
    assert before["standings"]

    await left(client, event.host, leaving)

    after = await event_page(client, event)
    assert (after["stage"], after["bracket"], after["standings"]) == (
        "complete",
        before["bracket"],
        before["standings"],
    )
    await assert_ownerless(client, event)


@either_way
async def test_a_completed_listed_event_stays_for_another_host_to_claim(
    client: httpx.AsyncClient, leaving: Leaving
):
    host = await create_host()
    lan = await lan_starting(-3 * DAY, host=host)

    await left(client, host, leaving)

    assert await lan_stage(client, lan) == "complete"
    assert await has_owner(client, lan.event_id) is False


@either_way
async def test_events_cancelled_once_they_had_begun_stay(
    client: httpx.AsyncClient, leaving: Leaving
):
    event, _ = await live_event(client)
    await add_player_profile(event.host)
    json_object(await cancel_as_host(client, event))
    lan = await lan_starting(-DAY, days=3, host=event.host)
    json_object(await staff_cancel(client, lan.event_id, await create_staff()))

    await left(client, event.host, leaving)

    assert await lan_stage(client, lan) == "cancelled"
    assert await has_owner(client, lan.event_id) is False
    assert (await event_page(client, event))["stage"] == "cancelled"
    await assert_ownerless(client, event)


@either_way
@pytest.mark.parametrize("order", ["paid", "refunded", "pending"])
async def test_an_event_with_a_paid_or_unreleased_pass_order_stays(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, leaving: Leaving, order: str
):
    host = await create_host()
    lan = await lan_starting(DAY, host=host)
    lan_pass = await add_tier(lan)
    if order == "pending":
        await order_up_to_payment(client, fake_stripe, lan_pass)
        # So the cancel can't release the order.
        fake_stripe.down = True
    else:
        await order_with_status(client, fake_stripe, lan_pass, order)
    json_object(await cancel(client, lan.event_id, host))

    await left(client, host, leaving)

    assert await lan_stage(client, lan) == "cancelled"
    assert await has_owner(client, lan.event_id) is False


@either_way
async def test_a_listed_lan_with_a_staff_built_bracket_stays_with_it(
    client: httpx.AsyncClient, leaving: Leaving
):
    host, staff = await create_host(), await create_staff()
    lan = await lan_starting(DAY, days=3, host=host)
    await add_tier(lan, requires_team=True, team_size=4)
    starts_at = (clock.now() + DAY).isoformat()
    created = await create_bracket(client, staff, lan, starts_at=starts_at)
    public_id = json_object(created, 201)["public_id"]
    json_object(await cancel(client, lan.event_id, host))

    await left(client, host, leaving)

    assert await lan_stage(client, lan) == "cancelled"
    assert await has_owner(client, lan.event_id) is False
    assert (await event_page(client, public_id))["stage"] == "cancelled"


@either_way
async def test_a_completed_event_stays_even_if_its_owner_is_staff(
    client: httpx.AsyncClient, leaving: Leaving
):
    # Staff could delete it themselves, but not as its owner.
    host = await create_host()
    async with AsyncSessionLocal.begin() as db:
        db.add(Admins(user_id=host.id, can_manage_money=True))
    lan = await lan_starting(-3 * DAY, host=host)

    await left(client, host, leaving)

    assert await lan_stage(client, lan) == "complete"


# ---- what goes ---------------------------------------------------------------------------


@either_way
async def test_events_the_owner_could_delete_go_with_them(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, leaving: Leaving
):
    event = await create_event()
    host = event.host
    await add_player_profile(host)
    await add_entries(event, 1)
    json_object(await cancel_as_host(client, event))
    lan = await lan_starting(DAY, host=host)
    await order_with_status(client, fake_stripe, await add_tier(lan), "expired")
    json_object(await cancel(client, lan.event_id, host))

    await left(client, host, leaving)

    assert [await status_of(client, gone) for gone in (event, lan)] == [404, 404]


async def test_deleting_an_account_again_finishes_it(client: httpx.AsyncClient):
    # The first try can stop after the account's data is gone but before its login is.
    host = await create_host()
    await left(client, host, "account")

    await left(client, host, "account")


async def test_draft_events_go_with_the_account(client: httpx.AsyncClient):
    host = await create_host()
    await start_draft(client, host, **LISTED_LAN)

    await left(client, host, "account")

    assert await draft_ids(client, host) == []


# ---- at the same time as a cancel or a publish -------------------------------------------


@either_way
@pytest.mark.parametrize("first", ["publish", "leave"])
async def test_a_listed_event_published_as_its_host_leaves_never_stays_up_without_an_owner(
    client: httpx.AsyncClient, leaving: Leaving, first: str
):
    host = await create_host()
    draft_id = await start_draft(client, host, **LISTED_LAN, hostProfile=host.profile_public_id)

    async def start(what: str) -> asyncio.Task[httpx.Response]:
        request = (
            publish_draft(client, host, draft_id)
            if what == "publish"
            else leave(client, host, leaving)
        )
        return asyncio.create_task(request)

    async with rows_held(select(UsersParent).where(UsersParent.id == host.id)):
        started = await start(first)
        await requests_waiting(1)
        then = await start("leave" if first == "publish" else "publish")
        await requests_waiting(2)
    outcomes = [await started, await then]

    assert outcomes[0].is_success, outcomes[0].text
    if first == "publish":
        assert outcomes[1].status_code == 409, outcomes[1].text
        assert await has_owner(client, draft_id) is True
    else:
        assert outcomes[1].is_error, outcomes[1].text
        assert json_list(await client.get("/events/all_lans")) == []


@either_way
async def test_a_host_can_leave_as_staff_cancel_their_event(
    client: httpx.AsyncClient, leaving: Leaving
):
    host, staff = await create_host(), await create_staff()
    lan = await lan_starting(DAY, host=host)

    # The cancel gets the event first, then tells the owner, who is leaving.
    async with rows_held(select(Events).where(Events.id == lan.event_id)):
        cancelling = asyncio.create_task(staff_cancel(client, lan.event_id, staff))
        await requests_waiting(1)
        deleting = asyncio.create_task(leave(client, host, leaving))
        await requests_waiting(2)
    cancelled, deleted = await asyncio.gather(cancelling, deleting)

    assert (cancelled.status_code, deleted.is_success) == (200, True), deleted.text
    # Cancelled before it began by the time the host goes, so it goes too.
    assert await status_of(client, lan) == 404
