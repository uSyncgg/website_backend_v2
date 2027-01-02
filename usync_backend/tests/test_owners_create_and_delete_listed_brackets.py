from datetime import timedelta
from typing import Any

import httpx
import pytest

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.host_data import Events
from tests.support.accounts import Account, create_account, create_staff, set_verified
from tests.support.audit_log import staff_actions_logged
from tests.support.event_records import is_stored, stored_event
from tests.support.fake_stripe import FakeStripe
from tests.support.hosted_events import (
    add_event_admin_to,
    award,
    delay,
    event_page,
    hosted_events,
    rule_on_match,
    seed_and_publish,
)
from tests.support.listed_brackets import (
    ListedBracket,
    bracket_settings,
    create_bracket,
    create_own_bracket,
    lan_entrants_url,
)
from tests.support.own_listings import own_listed
from tests.support.passes import Lan, Pass, add_tier, buy_pass
from tests.support.responses import assert_refused, every_page_of_events, json_object
from tests.support.whole_events import DAY, cancel, delete, lan_stage, lan_starting, start_lan

# The owner of a listed LAN creates and deletes its bracket (#359). Who may is in
# test_event_permissions.py, and the settings staff share in test_listed_lan_bracket_creation.py.

CANT_MOVE_STARTED = (
    "This event has started, so only uSync can move its start. Contact uSync support."
)


async def team_lan(owner: Account, **fields: Any) -> tuple[Lan, Pass]:
    """An Upcoming listed LAN of 3 days that sells a pass for teams of 2, with no bracket yet."""

    lan = await lan_starting(DAY, days=3, owner=owner, **fields)
    return lan, await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=2)


async def start_of(lan: Lan) -> str:
    async with AsyncSessionLocal() as db:
        starts_at = (await db.get_one(Events, lan.event_id)).starts_at
    if starts_at is None:
        raise ValueError("The LAN has no start")
    return starts_at.isoformat()


async def created_by(client: httpx.AsyncClient, owner: Account, lan: Lan, **settings: Any) -> str:
    """The public id of the bracket its owner creates, which starts when the LAN already does."""

    settings = {"starts_at": await start_of(lan)} | settings
    created = json_object(await create_own_bracket(client, owner, lan, **settings), 201)
    public_id: str = created["public_id"]
    return public_id


async def entrants_of(
    client: httpx.AsyncClient, public_id: str, account: Account
) -> list[dict[str, Any]]:
    url = lan_entrants_url(ListedBracket(public_id, account, []))
    entrants: list[dict[str, Any]] = json_object(await client.get(url, headers=account.headers))[
        "entrants"
    ]
    return entrants


async def with_a_result(client: httpx.AsyncClient, public_id: str, owner: Account) -> None:
    """Publishes the bracket with its entrants, and enters its first match's result."""

    bracket = ListedBracket(public_id, owner, [])
    seeds = [entrant["id"] for entrant in await entrants_of(client, public_id, owner)]
    await seed_and_publish(client, bracket, seeds, owner)
    json_object(await rule_on_match(client, bracket, "r0m0", award("a", best_of=3), owner))


# ---- creating --------------------------------------------------------------------------------


async def test_an_owner_creates_their_lans_bracket_with_the_settings_staff_have(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    owner = await create_account("host")
    lan, team_pass = await team_lan(owner)
    await buy_pass(client, fake_stripe, team_pass, team_name="Alpha")
    starts_at = clock.now() + timedelta(hours=30)

    created = json_object(
        await create_own_bracket(
            client,
            owner,
            lan,
            format="groups_double_elim",
            best_of=3,
            final_best_of=5,
            group_count=2,
            group_best_of=1,
            starts_at=starts_at.isoformat(),
        ),
        201,
    )

    # Nothing else: the staff pass page's own response could gain what hosts can't see.
    assert created.keys() == {"public_id"}
    page = await event_page(client, created["public_id"], owner)
    settings = ("format", "bestOf", "finalBestOf", "groupCount", "groupBestOf", "teamSize")
    assert [page[name] for name in settings] == ["groups_double_elim", 3, 5, 2, 1, "2v2"]
    assert (page["isEventOwner"], page["listedLan"], page["stage"]) == (True, True, "seeding")
    assert await start_of(lan) == starts_at.isoformat()
    entrants = await entrants_of(client, created["public_id"], owner)
    assert [entrant["name"] for entrant in entrants] == ["Alpha"]


async def dates_in_verified_list(client: httpx.AsyncClient) -> str:
    """The only verified LAN's, in the list each of uSync's servers caches for an hour."""

    [lan] = json_object(await client.get("/events/Halo/verified"))["lan_events"]
    day: str = lan["date"]
    return day


@pytest.mark.parametrize("by", ["owner", "staff", "a delay"])
async def test_a_new_start_shows_in_the_cached_lists_at_once(client: httpx.AsyncClient, by: str):
    owner, staff = await create_account("host"), await create_staff()
    await set_verified(owner)
    lan, _ = await team_lan(owner, host=owner)
    if by == "a delay":
        public_id = await created_by(client, owner, lan)
    before = await dates_in_verified_list(client)
    later = (clock.now() + 2 * DAY).isoformat()

    if by == "a delay":
        json_object(await delay(client, public_id, owner, later))
    elif by == "owner":
        json_object(await create_own_bracket(client, owner, lan, starts_at=later), 201)
    else:
        json_object(await create_bracket(client, staff, lan, starts_at=later), 201)

    assert await dates_in_verified_list(client) != before


async def test_the_formats_an_owner_picks_from_are_the_ones_staff_have(client: httpx.AsyncClient):
    owner, staff = await create_account("host"), await create_staff()

    offered = await client.get("/brackets/lan-formats", headers=owner.headers)

    of_staff = await client.get("/admin/passes/bracket-formats", headers=staff.headers)
    assert json_object(offered) == json_object(of_staff)
    assert "groups_double_elim" in [option["key"] for option in json_object(offered)["formats"]]


async def test_a_lan_gets_only_one_bracket(client: httpx.AsyncClient):
    owner = await create_account("host")
    lan, _ = await team_lan(owner)
    public_id = await created_by(client, owner, lan)

    again = await create_own_bracket(client, owner, lan)

    assert_refused(again, 409, "This listed LAN already has a bracket.")
    assert (await stored_event(public_id)).id == lan.event_id


@pytest.mark.parametrize("who", ["a stranger", "an event admin"])
async def test_nobody_else_learns_from_trying_that_a_draft_exists(
    client: httpx.AsyncClient, who: str
):
    owner = await create_account("host")
    lan, _ = await team_lan(owner)
    public_id = await created_by(client, owner, lan)
    account = (
        await create_account("host")
        if who == "a stranger"
        else await add_event_admin_to(client, public_id, owner)
    )

    assert_refused(await create_own_bracket(client, account, lan), 403, "Admins only")


async def test_creating_needs_a_login(client: httpx.AsyncClient):
    lan, _ = await team_lan(await create_account("host"))

    refused = await client.post(f"/events/{lan.event_id}/bracket", json=bracket_settings())

    assert refused.status_code == 401


# ---- the start, which is the LAN's own ---------------------------------------------------------


async def test_an_owner_cant_bring_a_lan_that_started_back_with_a_later_start(
    client: httpx.AsyncClient,
):
    owner = await create_account("host")
    lan, _ = await team_lan(owner)
    await start_lan(lan)
    later = (clock.now() + timedelta(hours=5)).isoformat()

    refused = await create_own_bracket(client, owner, lan, starts_at=later)

    assert_refused(refused, 409, CANT_MOVE_STARTED)
    assert await lan_stage(client, lan) == "underway"
    # As it is, it can still have one.
    await created_by(client, owner, lan)
    assert await lan_stage(client, lan) == "underway"


async def test_an_owner_cant_set_a_start_that_has_passed(client: httpx.AsyncClient):
    owner = await create_account("host")
    lan, _ = await team_lan(owner)
    passed = (clock.now() - timedelta(hours=1)).isoformat()

    refused = await create_own_bracket(client, owner, lan, starts_at=passed)

    assert_refused(refused, 422, "This start time has already passed. Pick a later one.")
    assert await lan_stage(client, lan) == "upcoming"


async def test_staff_still_pick_any_start(client: httpx.AsyncClient):
    lan, _ = await team_lan(await create_account("host"))
    await start_lan(lan)
    later = (clock.now() + timedelta(hours=5)).isoformat()

    json_object(await create_bracket(client, await create_staff(), lan, starts_at=later), 201)

    assert await start_of(lan) == later


@pytest.mark.parametrize("moves", [True, False])
async def test_an_owner_moving_the_start_clears_the_search_text_that_names_it(
    client: httpx.AsyncClient, moves: bool
):
    owner = await create_account("host")
    lan, _ = await team_lan(owner, seo_title="Friday's LAN")
    later = (clock.now() + timedelta(hours=30)).isoformat()

    await created_by(client, owner, lan, **({"starts_at": later} if moves else {}))

    async with AsyncSessionLocal() as db:
        title = (await db.get_one(Events, lan.event_id)).seo_title
    assert title == (None if moves else "Friday's LAN")


# ---- deleting --------------------------------------------------------------------------------


@pytest.mark.parametrize("built_by", ["its owner", "staff"])
async def test_an_owner_deletes_a_bracket_with_results_and_starts_over(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, built_by: str
):
    owner = await create_account("host")
    lan, team_pass = await team_lan(owner)
    for name in ("Alpha", "Bravo"):
        await buy_pass(client, fake_stripe, team_pass, team_name=name)
    if built_by == "staff":
        created = await create_bracket(
            client, await create_staff(), lan, starts_at=await start_of(lan)
        )
        public_id = json_object(created, 201)["public_id"]
    else:
        public_id = await created_by(client, owner, lan)
    await with_a_result(client, public_id, owner)
    assert (await event_page(client, public_id, owner))["canDelete"] is True

    deleted = await client.delete(f"/brackets/{public_id}", headers=owner.headers)

    assert deleted.status_code == 204, deleted.text
    assert await is_stored(lan.event_id, public_id) == (True, False)
    assert await staff_actions_logged("event_delete") == []
    [listing] = await own_listed(client, owner)
    assert (listing["stage"], listing["paidPasses"]) == ("upcoming", 2)

    again = await created_by(client, owner, lan)
    entrants = await entrants_of(client, again, owner)
    assert [(entrant["name"], entrant["source"]) for entrant in entrants] == [
        ("Alpha", "pass_order"),
        ("Bravo", "pass_order"),
    ]


async def test_an_event_admin_isnt_shown_and_cant_delete_the_bracket(client: httpx.AsyncClient):
    owner = await create_account("host")
    lan, _ = await team_lan(owner)
    public_id = await created_by(client, owner, lan)
    admin = await add_event_admin_to(client, public_id, owner)

    assert (await event_page(client, public_id, admin))["canDelete"] is False
    refused = await client.delete(f"/brackets/{public_id}", headers=admin.headers)

    assert_refused(refused, 404, "Event not found.")
    assert await is_stored(lan.event_id, public_id) == (True, True)


async def test_a_paid_pass_still_keeps_a_lan_with_a_bracket_from_being_deleted(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    owner = await create_account("host")
    lan, team_pass = await team_lan(owner)
    await buy_pass(client, fake_stripe, team_pass, team_name="Alpha")
    public_id = await created_by(client, owner, lan)
    json_object(await cancel(client, lan.event_id, owner))

    assert_refused(
        await delete(client, lan.event_id, owner),
        409,
        "Money has been paid into this event, so it can't be deleted. Refunding it doesn't change "
        "that.",
    )
    assert await is_stored(lan.event_id, public_id) == (True, True)


# ---- the dashboard -----------------------------------------------------------------------------


async def bracket_offers(client: httpx.AsyncClient, owner: Account) -> tuple[bool, str | None]:
    """Whether the owner's only listed event can get a bracket, and the one it has."""

    [listing] = await own_listed(client, owner)
    return listing["canCreateBracket"], listing["bracketId"]


async def test_the_owners_list_offers_to_create_a_bracket_then_links_it(client: httpx.AsyncClient):
    owner = await create_account("host")
    lan, _ = await team_lan(owner)
    assert await bracket_offers(client, owner) == (True, None)

    public_id = await created_by(client, owner, lan)
    assert await bracket_offers(client, owner) == (False, public_id)

    await client.delete(f"/brackets/{public_id}", headers=owner.headers)
    assert await bracket_offers(client, owner) == (True, None)


@pytest.mark.parametrize(
    "why", ["no passes", "no team pass", "convention", "two team sizes", "cancelled"]
)
async def test_a_bracket_isnt_offered_where_creating_one_would_be_refused(
    client: httpx.AsyncClient, why: str
):
    owner = await create_account("host")
    lan = await lan_starting(
        DAY, days=3, owner=owner, game="Conventions" if why == "convention" else "Halo"
    )
    if why != "no passes":
        await add_tier(lan, requires_team=why != "no team pass", team_size=2)
    if why == "two team sizes":
        await add_tier(lan, tier_name="Squads", requires_team=True, team_size=4)
    if why == "cancelled":
        json_object(await cancel(client, lan.event_id, owner))

    assert await bracket_offers(client, owner) == (False, None)
    refused = await create_own_bracket(client, owner, lan, starts_at=await start_of(lan))
    assert refused.status_code == (404 if why == "no passes" else 409)


async def test_an_owners_hosted_events_can_leave_out_their_listed_lans(client: httpx.AsyncClient):
    owner, other_owner = await create_account("host"), await create_account("host")
    lan, _ = await team_lan(owner)
    public_id = await created_by(client, owner, lan)
    admin = await add_event_admin_to(client, public_id, owner)
    others_lan, _ = await team_lan(other_owner)
    others = await created_by(client, other_owner, others_lan)

    async def hosting(account: Account) -> list[str]:
        events = await every_page_of_events(
            client,
            "/brackets/hosting",
            page_size=50,
            params={"own_listed": "false"},
            headers=account.headers,
        )
        return [event["id"] for event in events]

    assert await hosting(owner) == []
    assert await hosting(admin) == [public_id]
    assert await hosting(other_owner) == []
    # The site as it is now asks without it, and has no other way to the bracket.
    assert [event["id"] for event in await hosted_events(client, other_owner)] == [others]
