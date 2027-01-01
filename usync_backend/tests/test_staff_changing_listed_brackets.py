from dataclasses import dataclass

import httpx
import pytest

from app.core.db import AsyncSessionLocal
from app.models.host_data import Events
from tests.support.accounts import Account, create_account, create_staff, make_staff
from tests.support.audit_log import staff_changes_by
from tests.support.event_permissions import ACTIONS, ALLOWED, World, account_for, build_world
from tests.support.hosted_events import event_page
from tests.support.listed_brackets import (
    add_listed_entrant,
    create_bracket,
    lan_entrants_url,
    listed_bracket,
)
from tests.support.notifications import told_of_staff
from tests.support.passes import Lan, add_tier, create_lan
from tests.support.responses import json_object

# uSync staff stepping in on a listed LAN's bracket, whoever built it (#360): each change is in the
# admin audit log and its owner is told, once, by either of the routes staff can use. Who may do each
# action is in the event permission table.


@dataclass(frozen=True)
class StaffChange:
    """A row of the permissions table: what the audit log calls it, and what the owner is told."""

    name: str
    logged_as: str
    told: str


STAFF_CHANGES = [
    StaffChange("edit_best_of", "event_edit", "edited {}."),
    StaffChange("delay", "event_delay", "moved the start of {}."),
    StaffChange("delay_once_its_lan_started", "event_delay", "moved the start of {}."),
    StaffChange("save_draft", "event_draft_save", "seeded the bracket for {}."),
    StaffChange("reset_draft", "event_draft_reset", "reset the draft bracket for {}."),
    StaffChange("publish", "event_publish", "published the bracket for {}."),
    StaffChange("rule_on_match", "event_match_ruling", "ruled on a match in {}."),
    StaffChange("revert_ruling", "event_ruling_revert", "reverted a ruling in {}."),
    *(
        StaffChange(name, logged_as, told)
        for names, logged_as, told in (
            (
                ("reset_published_bracket", "staff_reset_bracket"),
                "event_bracket_reset",
                "reset the published bracket for {}.",
            ),
            (
                ("add_listed_bracket_entrant", "staff_add_entrant"),
                "event_entrant_add",
                "added an entrant to {}.",
            ),
            (
                ("change_listed_bracket_entrant", "staff_change_entrant"),
                "event_entrant_edit",
                "edited an entrant in {}.",
            ),
            (
                ("remove_listed_bracket_entrant", "staff_remove_entrant"),
                "event_entrant_remove",
                "removed an entrant from {}.",
            ),
            (
                ("build_playoff", "staff_build_playoff"),
                "event_playoff_build",
                "built the playoff for {}.",
            ),
            (
                ("reset_playoff", "staff_reset_playoff"),
                "event_playoff_reset",
                "reset the playoff for {}.",
            ),
        )
        for name in names
    ),
]
each_change = pytest.mark.parametrize("change", STAFF_CHANGES, ids=lambda change: change.name)


async def world_for(client: httpx.AsyncClient, change: StaffChange) -> World:
    return await build_world(client, "listed", ACTIONS[change.name].stage, entered=False)


async def lan_with_team_pass(owner: Account | None) -> Lan:
    lan = await create_lan(owner=owner, host=owner)
    await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=2)
    return lan


@each_change
async def test_a_staff_change_is_logged_and_its_owner_told_once_without_a_name(
    client: httpx.AsyncClient, change: StaffChange
):
    world, staff = await world_for(client, change), await create_staff(can_manage_money=False)
    about = {
        "event_id": world.public_id,
        "event_name": (await event_page(client, world.public_id))["name"],
    }
    # The staff member who built it was announced too.
    told_before = await told_of_staff(client, world.owner)

    assert await ACTIONS[change.name].perform(client, world, staff) == ALLOWED

    [(logged_as, details)] = await staff_changes_by(staff)
    assert logged_as == change.logged_as
    assert isinstance(details, dict)
    assert about.items() <= details.items()
    # With no event_path, it links to the bracket.
    summary = f"uSync staff {change.told.format(about['event_name'])}"
    told = await told_of_staff(client, world.owner)
    assert told == [about | {"summary": summary}, *told_before]
    assert await told_of_staff(client, world.accepted_admin) == []


@pytest.mark.parametrize("role", ["event_owner", "accepted_event_admin"])
@pytest.mark.parametrize(
    "change",
    [change for change in STAFF_CHANGES if change.name != "delay_once_its_lan_started"],
    ids=lambda change: change.name,
)
async def test_staff_who_run_the_lan_act_as_themselves(
    client: httpx.AsyncClient, change: StaffChange, role: str
):
    world = await world_for(client, change)
    account = await account_for(
        world, "event_owner" if role == "event_owner" else "accepted_event_admin"
    )
    await make_staff(account)
    told_before = await told_of_staff(client, world.owner)

    assert await ACTIONS[change.name].perform(client, world, account) == ALLOWED

    logged = [name for name, _ in await staff_changes_by(account)]
    assert logged == []
    assert await told_of_staff(client, world.owner) == told_before


async def test_only_staff_can_delay_a_started_lan_so_an_event_admins_is_logged(
    client: httpx.AsyncClient,
):
    world = await build_world(client, "listed", "open", entered=False)
    await make_staff(world.accepted_admin)
    told_before = await told_of_staff(client, world.owner)

    delay = ACTIONS["delay_once_its_lan_started"]
    assert await delay.perform(client, world, world.accepted_admin) == ALLOWED

    assert [name for name, _ in await staff_changes_by(world.accepted_admin)] == ["event_delay"]
    assert len(await told_of_staff(client, world.owner)) == len(told_before) + 1


@each_change
async def test_a_change_to_a_lan_with_no_owner_is_only_logged(
    client: httpx.AsyncClient, change: StaffChange
):
    world, staff = await world_for(client, change), await create_staff(can_manage_money=False)
    assert world.lan is not None
    async with AsyncSessionLocal.begin() as db:
        (await db.get_one(Events, world.lan.event_id)).user_id = None
    told_before = await told_of_staff(client, world.owner)

    assert await ACTIONS[change.name].perform(client, world, staff) == ALLOWED

    assert [name for name, _ in await staff_changes_by(staff)] == [change.logged_as]
    assert await told_of_staff(client, world.owner) == told_before


# ---- creating and deleting -------------------------------------------------------------------


async def test_creating_a_bracket_is_logged_and_the_owner_told(client: httpx.AsyncClient):
    owner, staff = await create_account("host"), await create_staff(can_manage_money=False)
    lan = await lan_with_team_pass(owner)

    created = json_object(await create_bracket(client, staff, lan), 201)

    about = {"event_id": created["public_id"], "event_name": "Test LAN"}
    assert await staff_changes_by(staff) == [
        (
            "event_bracket_create",
            about | {"format": "single_elim", "starts_at": "2030-01-01T18:00:00+00:00"},
        )
    ]
    summary = "uSync staff created the bracket for Test LAN."
    assert await told_of_staff(client, owner) == [about | {"summary": summary}]


async def test_deleting_a_bracket_is_logged_and_links_the_owner_to_the_lan(
    client: httpx.AsyncClient,
):
    owner, staff, builder = await create_account("host"), await create_staff(), await create_staff()
    lan = await lan_with_team_pass(owner)
    created = json_object(await create_bracket(client, builder, lan), 201)
    public_id = created["public_id"]

    deleted = await client.delete(f"/brackets/{public_id}", headers=staff.headers)

    assert deleted.status_code == 204, deleted.text
    about = {"event_id": public_id, "event_name": "Test LAN"}
    assert await staff_changes_by(staff) == [("event_delete", about)]
    assert (await told_of_staff(client, owner))[0] == {
        "event_id": str(lan.event_id),
        "event_name": "Test LAN",
        "event_path": f"/lans/{lan.slug}",
        "summary": "uSync staff deleted the bracket for Test LAN.",
    }


async def test_creating_and_deleting_without_an_owner_is_only_logged(client: httpx.AsyncClient):
    staff = await create_staff()
    created = json_object(await create_bracket(client, staff, await lan_with_team_pass(None)), 201)

    deleted = await client.delete(f"/brackets/{created['public_id']}", headers=staff.headers)

    assert deleted.status_code == 204, deleted.text
    logged = [name for name, _ in await staff_changes_by(staff)]
    assert logged == ["event_bracket_create", "event_delete"]


async def test_staff_who_own_the_lan_create_its_bracket_as_themselves(client: httpx.AsyncClient):
    owner = await create_account("host")
    await make_staff(owner)

    json_object(await create_bracket(client, owner, await lan_with_team_pass(owner)), 201)

    assert await staff_changes_by(owner) == []
    assert await told_of_staff(client, owner) == []


# ---- what the log says -----------------------------------------------------------------------


async def test_an_entrant_change_is_logged_with_what_it_changed(client: httpx.AsyncClient):
    owner, staff, builder = await create_account("host"), await create_staff(), await create_staff()
    lan = await lan_with_team_pass(owner)
    public_id = json_object(await create_bracket(client, builder, lan), 201)["public_id"]
    added = await add_listed_entrant(client, builder, lan, "Alpha")
    entrant_id = added["entrants"][0]["id"]
    url = f"/brackets/{public_id}/lan-entrants/{entrant_id}"
    change = {"name": "Alpha Esports", "gamertags": ["Ace", "Bolt"]}

    json_object(await client.patch(url, json=change, headers=staff.headers))
    # Sent again, it changes nothing.
    json_object(await client.patch(url, json=change, headers=staff.headers))

    assert await staff_changes_by(staff) == [
        (
            "event_entrant_edit",
            {
                "event_id": public_id,
                "event_name": "Test LAN",
                "entrant": "Alpha Esports",
                "old_name": "Alpha",
                "new_name": "Alpha Esports",
                "old_gamertags": "",
                "new_gamertags": "Ace, Bolt",
            },
        )
    ]


async def test_a_refused_change_isnt_logged_or_told(client: httpx.AsyncClient):
    world = await build_world(client, "listed", "live", entered=False)
    staff = await create_staff()
    told_before = await told_of_staff(client, world.owner)

    refused = await client.post(
        lan_entrants_url(world), json={"name": "Late", "gamertags": []}, headers=staff.headers
    )

    assert refused.status_code == 409
    assert await staff_changes_by(staff) == []
    assert await told_of_staff(client, world.owner) == told_before


async def test_throwing_a_draft_away_by_the_published_resets_route_is_logged_as_a_draft(
    client: httpx.AsyncClient,
):
    bracket = await listed_bracket(client, "single_elim", 2)
    staff, url = await create_staff(), f"/brackets/{bracket.public_id}/bracket"
    json_object(await client.put(url, json={"seeds": bracket.seeds}, headers=bracket.staff.headers))

    json_object(await client.delete(f"{url}/published", headers=staff.headers))

    assert [name for name, _ in await staff_changes_by(staff)] == ["event_draft_reset"]
