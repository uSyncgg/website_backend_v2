import asyncio
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core.db import AsyncSessionLocal
from app.models.admin import AdminAuditLog
from app.models.brackets import BracketEntries, BracketEntryPlayers, BracketEvents
from app.models.host_data import Events
from app.models.wallet import LedgerAccounts
from app.services.sweeper import sweep_once
from tests.support.accounts import Account, add_player_profile, create_account, create_staff
from tests.support.completed_events import complete_event, remove_profile
from tests.support.event_records import is_stored, stored_event
from tests.support.fake_supabase import FakeSupabase
from tests.support.hosted_events import (
    HostedEvent,
    Team,
    add_entry,
    add_event_admin,
    create_event,
    create_team,
    event_page,
    give_to,
    live_event,
    post_event,
    report_score,
)
from tests.support.listed_brackets import create_bracket
from tests.support.locks import requests_waiting, rows_held
from tests.support.money import fund_wallet
from tests.support.outside_services import OutsideServices
from tests.support.passes import Lan, add_tier, create_lan
from tests.support.wallets import WalletBalances, wallet_balances

# Whoever owns an event runs it, can't play in it and holds its money. The profile shown as its
# host gives nobody anything: an owned event shows one of its owner's profiles, and an unowned one
# can show anyone's.


async def show_as_host(event: HostedEvent, host: Account) -> None:
    """Changes the host the event shows, but not its owner."""

    async with AsyncSessionLocal.begin() as db:
        (await db.get_one(BracketEvents, event.id)).event.host_profile_id = host.profile_id


async def disown(public_id: str) -> None:
    """Takes the event's owner away (as deleting their account does), keeping the host it shows."""

    async with AsyncSessionLocal.begin() as db:
        event = (
            await db.execute(select(BracketEvents).where(BracketEvents.public_id == public_id))
        ).scalar_one()
        event.event.user_id = None


async def event_without_its_host_profile() -> HostedEvent:
    """Its owner is the host's account, which has only a player profile left."""

    event = await create_event()
    await add_player_profile(event.host)
    await remove_profile(event.host)
    return event


async def access_shown(
    client: httpx.AsyncClient, public_id: str, account: Account
) -> tuple[bool, bool]:
    """Whether the event's page offers the account the manager's and the owner's buttons."""

    page = await event_page(client, public_id, account)
    return page["canManage"], page["isEventOwner"]


async def dashboard(client: httpx.AsyncClient, account: Account) -> list[tuple[str, bool, bool]]:
    response = await client.get("/brackets/hosting", headers=account.headers)
    assert response.status_code == 200, response.text
    return [
        (event["id"], event["canManage"], event["isEventOwner"])
        for event in response.json()["events"]
    ]


async def edit(client: httpx.AsyncClient, public_id: str, account: Account) -> httpx.Response:
    return await client.patch(f"/brackets/{public_id}", json={"bestOf": 5}, headers=account.headers)


async def delay(client: httpx.AsyncClient, public_id: str, account: Account) -> httpx.Response:
    return await client.post(
        f"/brackets/{public_id}/delays",
        json={"startsAt": "2030-01-01T19:00:00Z"},
        headers=account.headers,
    )


async def invite(
    client: httpx.AsyncClient, public_id: str, account: Account, admin: Account
) -> httpx.Response:
    return await client.post(
        f"/brackets/{public_id}/admins",
        json={"profile": admin.profile_public_id},
        headers=account.headers,
    )


async def remove_admin(
    client: httpx.AsyncClient, public_id: str, account: Account, admin_id: str
) -> httpx.Response:
    return await client.delete(f"/brackets/{public_id}/admins/{admin_id}", headers=account.headers)


async def cancel(client: httpx.AsyncClient, public_id: str, account: Account) -> httpx.Response:
    return await client.post(f"/brackets/{public_id}/cancel", headers=account.headers)


async def delete(client: httpx.AsyncClient, public_id: str, account: Account) -> httpx.Response:
    return await client.delete(f"/brackets/{public_id}", headers=account.headers)


async def notifications(client: httpx.AsyncClient, account: Account) -> list[str]:
    response = await client.get("/notifications", headers=account.headers)
    assert response.status_code == 200, response.text
    return [notification["type"] for notification in response.json()]


# ---- hosted events ---------------------------------------------------------------


async def test_an_owner_runs_their_event_once_its_host_profile_is_gone(
    client: httpx.AsyncClient,
):
    event = await event_without_its_host_profile()
    owner, public_id = event.host, event.public_id

    assert await access_shown(client, public_id, owner) == (True, True)
    assert await dashboard(client, owner) == [(public_id, True, True)]
    assert (await edit(client, public_id, owner)).json()["bestOf"] == 5
    assert (await delay(client, public_id, owner)).status_code == 200
    admin = await create_account()
    invited = await invite(client, public_id, owner, admin)
    assert invited.status_code == 200, invited.text
    removed = await remove_admin(client, public_id, owner, invited.json()["admins"][0]["id"])
    assert (removed.status_code, removed.json()["admins"]) == (200, [])
    cancelled = await cancel(client, public_id, owner)
    assert (cancelled.status_code, cancelled.json()["stage"]) == (200, "cancelled")


async def test_an_owner_can_delete_their_event_once_its_host_profile_is_gone(
    client: httpx.AsyncClient,
):
    event = await event_without_its_host_profile()
    event_id = (await stored_event(event.public_id)).id
    assert (await cancel(client, event.public_id, event.host)).status_code == 200

    assert (await delete(client, event.public_id, event.host)).status_code == 204

    assert await is_stored(event_id, event.public_id) == (False, False)


@pytest.mark.parametrize("who", ["shown host", "stranger"])
async def test_an_account_that_isnt_the_owner_cant_run_the_event(
    client: httpx.AsyncClient, who: str
):
    event, owner = await create_event(), await create_account("host")
    await give_to(event, owner)
    invited = await invite(client, event.public_id, owner, await create_account())
    admin_id = invited.json()["admins"][0]["id"]
    account = event.host if who == "shown host" else await create_account("host")
    public_id = event.public_id

    assert await access_shown(client, public_id, account) == (False, False)
    assert await dashboard(client, account) == []
    admin = await create_account()
    refused = [
        await edit(client, public_id, account),
        await delay(client, public_id, account),
        await invite(client, public_id, account, admin),
        await remove_admin(client, public_id, account, admin_id),
        await cancel(client, public_id, account),
        await delete(client, public_id, account),
    ]
    assert {response.status_code for response in refused} == {404}
    page = await event_page(client, public_id, owner)
    assert (page["bestOf"], page["stage"]) == (3, "registration")
    assert [admin["id"] for admin in page["admins"]] == [admin_id]
    assert page["hostProfile"] == event.host.profile_public_id
    assert await dashboard(client, owner) == [(public_id, True, True)]


async def test_an_event_admin_runs_the_event_but_cant_cancel_delete_or_invite(
    client: httpx.AsyncClient,
):
    event = await create_event()
    admin = await add_event_admin(client, event)
    public_id = event.public_id

    assert await access_shown(client, public_id, admin) == (True, False)
    assert await dashboard(client, admin) == [(public_id, True, False)]
    assert (await edit(client, public_id, admin)).status_code == 200
    assert (await delay(client, public_id, admin)).status_code == 200
    refused = [
        await invite(client, public_id, admin, await create_account()),
        await cancel(client, public_id, admin),
        await delete(client, public_id, admin),
    ]
    assert [response.status_code for response in refused] == [404] * 3


# ---- a listed LAN's staff-built bracket ------------------------------------------


async def staff_built_bracket(
    client: httpx.AsyncClient, staff: Account, **lan: Any
) -> tuple[Lan, str]:
    """A bracket with 2 entrants that staff built for a listed LAN, still a draft."""

    listed = await create_lan(**lan)
    await add_tier(listed, requires_team=True, team_size=2)
    created = await create_bracket(client, staff, listed)
    assert created.status_code == 201, created.text
    for name in ("Alpha", "Bravo"):
        added = await client.post(
            f"/admin/passes/events/{listed.event_id}/bracket/entrants",
            json={"name": name, "gamertags": []},
            headers=staff.headers,
        )
        assert added.status_code == 201, added.text
    return listed, created.json()["public_id"]


async def run_bracket(
    client: httpx.AsyncClient, public_id: str, account: Account
) -> list[httpx.Response]:
    """Changes its best of, delays it, seeds it, publishes it and enters a result."""

    page = await event_page(client, public_id, account)
    url = f"/brackets/{public_id}"
    seeds = {"seeds": [entrant["id"] for entrant in page["entrants"]]}
    award = {"action": "award", "scoreA": 3, "scoreB": 1}
    headers = account.headers
    return [
        await edit(client, public_id, account),
        await delay(client, public_id, account),
        await client.put(f"{url}/bracket", json=seeds, headers=headers),
        await client.post(f"{url}/bracket/publish", headers=headers),
        await client.post(f"{url}/matches/r0m0/ruling", json=award, headers=headers),
    ]


@pytest.mark.parametrize("shown_as_host", [True, False], ids=["shown as host", "no host shown"])
async def test_a_listed_lans_owner_runs_its_staff_built_bracket(
    client: httpx.AsyncClient, shown_as_host: bool
):
    # Basai Crown Series' owner is its host. A claimed LAN has an owner but shows no host.
    owner, staff = await create_account("host"), await create_staff(can_manage_money=False)
    lan, public_id = await staff_built_bracket(
        client, staff, owner=owner, host=owner if shown_as_host else None
    )

    assert await access_shown(client, public_id, owner) == (True, True)
    assert await dashboard(client, owner) == [(public_id, True, True)]
    ran = await run_bracket(client, public_id, owner)
    assert [response.status_code for response in ran] == [200] * 5, [
        response.text for response in ran
    ]

    # Staff built it, so only they can delete it.
    assert (await delete(client, public_id, owner)).status_code == 404
    assert await is_stored(lan.event_id, public_id) == (True, True)


async def test_a_listed_lans_owner_can_cancel_its_staff_built_bracket(client: httpx.AsyncClient):
    owner = await create_account("host")
    _, public_id = await staff_built_bracket(client, await create_staff(), owner=owner)

    cancelled = await cancel(client, public_id, owner)

    assert (cancelled.status_code, cancelled.json()["stage"]) == (200, "cancelled")


@pytest.mark.parametrize("owned", [True, False], ids=["with an owner", "with no owner"])
async def test_staff_run_a_staff_built_bracket_but_cant_cancel_or_delete_it(
    client: httpx.AsyncClient, owned: bool
):
    staff = await create_staff(can_manage_money=False)
    owner = await create_account("host") if owned else None
    _, public_id = await staff_built_bracket(client, staff, owner=owner)

    assert await access_shown(client, public_id, staff) == (True, False)
    ran = await run_bracket(client, public_id, staff)
    assert [response.status_code for response in ran] == [200] * 5, [
        response.text for response in ran
    ]
    refused = [await cancel(client, public_id, staff), await delete(client, public_id, staff)]
    assert [response.status_code for response in refused] == [404, 404]


async def test_nobody_else_runs_a_staff_built_bracket(client: httpx.AsyncClient):
    _, public_id = await staff_built_bracket(client, await create_staff())
    stranger = await create_account("host")

    assert await access_shown(client, public_id, stranger) == (False, False)
    assert await dashboard(client, stranger) == []
    refused = [
        *await run_bracket(client, public_id, stranger),
        await cancel(client, public_id, stranger),
        await delete(client, public_id, stranger),
    ]
    assert [response.status_code for response in refused] == [404] * 7


@pytest.mark.parametrize("owned", [True, False], ids=["with an owner", "with no owner"])
async def test_staff_with_money_access_control_a_staff_built_bracket(
    client: httpx.AsyncClient, owned: bool
):
    staff, admin = await create_staff(), await create_account()
    owner = await create_account("host") if owned else None
    lan, public_id = await staff_built_bracket(client, staff, owner=owner)

    # isEventOwner stays the owner's: the host's own cancel button isn't for staff.
    assert await access_shown(client, public_id, staff) == (True, False)
    invited = await invite(client, public_id, staff, admin)
    assert invited.status_code == 200, invited.text
    [pending] = (await client.get("/brackets/admin-invites", headers=admin.headers)).json()
    accepted = await client.post(
        f"/brackets/admin-invites/{pending['id']}", json={"accept": True}, headers=admin.headers
    )
    assert accepted.status_code == 200, accepted.text
    assert await access_shown(client, public_id, admin) == (True, False)
    ran = await run_bracket(client, public_id, admin)
    assert [response.status_code for response in ran] == [200] * 5, [
        response.text for response in ran
    ]
    refused = [
        await invite(client, public_id, admin, await create_account()),
        await cancel(client, public_id, admin),
        await delete(client, public_id, admin),
    ]
    assert [response.status_code for response in refused] == [404] * 3

    removed = await remove_admin(client, public_id, staff, pending["id"])
    assert (removed.status_code, removed.json()["admins"]) == (200, [])
    assert await access_shown(client, public_id, admin) == (False, False)
    assert (await delete(client, public_id, staff)).status_code == 204
    assert await is_stored(lan.event_id, public_id) == (True, False)


async def staff_changes_logged() -> list[tuple[str, str, Any]]:
    """Who did what to events, oldest first, from the admin audit log."""

    async with AsyncSessionLocal() as db:
        rows = await db.scalars(
            select(AdminAuditLog)
            .where(AdminAuditLog.action.like("event_%"))
            .order_by(AdminAuditLog.id)
        )
        return [(row.admin_email, row.action, row.details) for row in rows]


async def test_staff_changes_to_a_staff_built_bracket_are_logged(client: httpx.AsyncClient):
    staff, admin = await create_staff(), await create_account()
    _, public_id = await staff_built_bracket(client, staff)
    event = {"event_id": public_id, "event_name": (await stored_event(public_id)).name}

    invited = await invite(client, public_id, staff, admin)
    await remove_admin(client, public_id, staff, invited.json()["admins"][0]["id"])
    assert (await delete(client, public_id, staff)).status_code == 204

    created = {"format": "single_elim", "starts_at": "2030-01-01T18:00:00+00:00"}
    assert await staff_changes_logged() == [
        (staff.email, "event_bracket_create", event | created),
        (staff.email, "event_entrant_add", event | {"entrant": "Alpha"}),
        (staff.email, "event_entrant_add", event | {"entrant": "Bravo"}),
        (staff.email, "event_admin_invite", event | {"player": admin.username}),
        (staff.email, "event_admin_remove", event | {"player": admin.username}),
        (staff.email, "event_delete", event),
    ]


async def test_only_staff_acting_as_staff_are_logged(client: httpx.AsyncClient):
    staff, admin = await create_staff(), await create_account()
    _, public_id = await staff_built_bracket(client, staff, owner=staff)

    stepped_down = await invite(client, public_id, staff, admin)
    await remove_admin(client, public_id, admin, stepped_down.json()["admins"][0]["id"])
    removed = await invite(client, public_id, staff, admin)
    await remove_admin(client, public_id, staff, removed.json()["admins"][0]["id"])
    assert await staff_changes_logged() == []

    # Owning the LAN doesn't let anyone delete its bracket, so this is always done as staff.
    assert (await delete(client, public_id, staff)).status_code == 204

    event = {"event_id": public_id, "event_name": "Test LAN"}
    assert await staff_changes_logged() == [(staff.email, "event_delete", event)]


async def test_staff_with_money_access_cancel_a_staff_built_bracket_their_own_way(
    client: httpx.AsyncClient,
):
    staff = await create_staff()
    _, public_id = await staff_built_bracket(client, staff)

    as_host = await cancel(client, public_id, staff)
    as_staff = await client.post(
        f"/admin/events/{public_id}/cancel", json={"reason": "Called off"}, headers=staff.headers
    )

    assert (as_host.status_code, as_staff.status_code) == (404, 200)
    assert (await stored_event(public_id)).cancel_reason == "admin"


async def test_staff_can_cancel_a_claimed_lans_bracket_while_its_owner_deletes_their_account(
    client: httpx.AsyncClient, outside_services: OutsideServices
):
    outside_services.allow("supabase.invalid", FakeSupabase())
    owner, staff = await create_account("host"), await create_staff()
    lan, public_id = await staff_built_bracket(client, staff, owner=owner)

    # The cancel gets the event first, then tells the owner, whose account is being deleted.
    async with rows_held(select(Events).where(Events.id == lan.event_id)):
        cancelling = asyncio.create_task(
            client.post(
                f"/admin/events/{public_id}/cancel",
                json={"reason": "Called off"},
                headers=staff.headers,
            )
        )
        await requests_waiting(1)
        deleting = asyncio.create_task(client.delete("/users/me", headers=owner.headers))
        await requests_waiting(2)
    cancelled, deleted = await asyncio.gather(cancelling, deleting)

    assert (cancelled.status_code, deleted.status_code) == (200, 204)
    event = await stored_event(public_id)
    assert (event.cancel_reason, event.user_id) == ("admin", None)


async def test_staff_cant_delete_a_staff_built_bracket_that_held_money(client: httpx.AsyncClient):
    staff = await create_staff()
    lan, public_id = await staff_built_bracket(client, staff)
    async with AsyncSessionLocal.begin() as db:
        bracket_id = await db.scalar(
            select(BracketEvents.id).where(BracketEvents.public_id == public_id)
        )
        db.add(LedgerAccounts(type="event_pool", event_id=bracket_id))

    assert (await delete(client, public_id, staff)).status_code == 409

    assert await is_stored(lan.event_id, public_id) == (True, True)


async def test_only_the_owner_and_money_staff_change_a_staff_built_brackets_admins(
    client: httpx.AsyncClient,
):
    owner, player = await create_account("host"), await create_account()
    other_staff = await create_staff(can_manage_money=False)
    stranger = await create_account("host")
    _, public_id = await staff_built_bracket(client, other_staff, owner=owner)
    invited = await invite(client, public_id, owner, player)
    assert invited.status_code == 200, invited.text
    admin_id = invited.json()["admins"][0]["id"]

    for account in (other_staff, stranger):
        refused = [
            await invite(client, public_id, account, await create_account()),
            await remove_admin(client, public_id, account, admin_id),
        ]
        assert [response.status_code for response in refused] == [404, 404]

    assert (await remove_admin(client, public_id, owner, admin_id)).status_code == 200


# ---- what else follows from owning or hosting ------------------------------------


async def register(client: httpx.AsyncClient, public_id: str, team: Team) -> httpx.Response:
    return await client.post(
        f"/brackets/{public_id}/registration",
        json={
            "teamId": team.public_id,
            "players": [player.profile_public_id for player in team.players],
            "email": team.captain.email,
        },
        headers=team.captain.headers,
    )


async def test_the_owner_cant_play(client: httpx.AsyncClient):
    event, team = await create_event(), await create_team(players=2)
    await give_to(event, team.captain)

    entered = await register(client, event.public_id, team)

    assert entered.status_code == 409, entered.text
    assert "helping run this event" in entered.json()["detail"]


async def test_the_shown_host_of_an_unowned_event_runs_nothing_and_can_play(
    client: httpx.AsyncClient,
):
    event, team = await create_event(), await create_team(players=2)
    await show_as_host(event, team.captain)
    await disown(event.public_id)

    assert await access_shown(client, event.public_id, team.captain) == (False, False)
    assert (await edit(client, event.public_id, team.captain)).status_code == 404
    entered = await register(client, event.public_id, team)
    assert entered.status_code == 200, entered.text


async def test_the_shown_host_of_an_unowned_listed_lan_runs_nothing_and_can_play(
    client: httpx.AsyncClient,
):
    host, staff = await create_account("host"), await create_staff(can_manage_money=False)
    _, public_id = await staff_built_bracket(client, staff, host=host)
    await disown(public_id)
    async with AsyncSessionLocal.begin() as db:
        entry = (
            await db.scalars(
                select(BracketEntries)
                .join(BracketEvents, BracketEvents.id == BracketEntries.event_id)
                .where(BracketEvents.public_id == public_id)
                .limit(1)
            )
        ).one()
        db.add(
            BracketEntryPlayers(
                event_id=entry.event_id, entry_id=entry.id, profile_id=host.profile_id
            )
        )

    assert await access_shown(client, public_id, host) == (False, False)
    assert await dashboard(client, host) == []
    refused = await run_bracket(client, public_id, host)
    assert [response.status_code for response in refused] == [404] * 5
    ran = await run_bracket(client, public_id, staff)
    assert [response.status_code for response in ran] == [200] * 5, [
        response.text for response in ran
    ]


async def test_an_event_is_posted_only_from_one_of_its_owners_profiles(client: httpx.AsyncClient):
    poster, other_host = await create_account("host"), await create_account("host")

    posted = await post_event(client, poster, hostProfile=other_host.profile_public_id)

    assert (posted.status_code, posted.json()["detail"]) == (
        403,
        "Post events from a host profile.",
    )


async def test_the_owner_not_the_shown_host_hears_about_the_event(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    owner = await create_account()
    await give_to(event, owner)

    invited = await invite(client, event.public_id, owner, admin := await create_account())
    assert invited.status_code == 200, invited.text
    itself = await invite(client, event.public_id, owner, owner)
    accepted = await client.post(
        f"/brackets/admin-invites/{invited.json()['admins'][0]['id']}",
        json={"accept": True},
        headers=admin.headers,
    )
    assert accepted.status_code == 200, accepted.text
    await report_score(client, event, entries[0], 2, 1)
    await report_score(client, event, entries[3], 0, 2)

    assert (itself.status_code, itself.json()["detail"]) == (409, "You already run this event.")
    assert sorted(await notifications(client, owner)) == ["admin_joined", "issue_opened"]
    assert await notifications(client, event.host) == []


@pytest.mark.usefixtures("fake_realtime")
async def test_an_owner_without_a_host_profile_settles_matches_as_their_other_profile(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client)
    await add_player_profile(event.host)
    await remove_profile(event.host)
    await report_score(client, event, entries[0], 2, 1)
    await report_score(client, event, entries[3], 0, 2)
    headers, url = event.host.headers, f"/brackets/{event.public_id}"

    joined = await client.post(f"{url}/matches/r0m0/chat/join", headers=headers)
    [issue] = (await client.get(f"{url}/issues", headers=headers)).json()["open"]
    dismissed = await client.post(f"{url}/issues/{issue['id']}/dismiss", headers=headers)

    assert joined.status_code == 200, joined.text
    assert dismissed.status_code == 200, dismissed.text
    assert dismissed.json()["closed"][0]["closedBy"] is not None


async def test_the_hosts_share_is_paid_to_the_owner(client: httpx.AsyncClient):
    event = await create_event(team_size=1, entry_fee_cents=1000, host_cut_bps=1000)
    owner = await create_account("host")
    entries = [await add_entry(event, await create_team(1)) for _ in range(2)]
    await complete_event(event, entries)
    await give_to(event, owner)

    await sweep_once()

    assert await wallet_balances(client, owner) == WalletBalances(earnings=190)
    assert await wallet_balances(client, event.host) == WalletBalances()


async def test_the_guarantee_is_paid_in_from_the_owners_wallet(client: httpx.AsyncClient):
    event = await create_event(registration_open=False)
    owner = await create_account("host")
    await give_to(event, owner)
    for account in (owner, event.host):
        await fund_wallet(account, deposited_cents=5000)

    opened = await client.patch(
        f"/brackets/{event.public_id}",
        json={
            "prizeFunding": "guaranteed",
            "guaranteeCents": 5000,
            "payoutStructure": [10_000],
            "registrationOpen": True,
        },
        headers=owner.headers,
    )

    assert opened.status_code == 200, opened.text
    assert await wallet_balances(client, owner) == WalletBalances()
    assert await wallet_balances(client, event.host) == WalletBalances(deposited=5000)


async def test_deleting_the_shown_host_keeps_an_unowned_event(client: httpx.AsyncClient):
    event = await create_event()
    await add_player_profile(event.host)
    assert (await cancel(client, event.public_id, event.host)).status_code == 200
    await disown(event.public_id)

    deleted = await client.delete("/users/me/profiles/host", headers=event.host.headers)

    assert deleted.status_code == 200, deleted.text
    assert (await event_page(client, event.public_id))["hostProfile"] is None
    assert (await stored_event(event.public_id)).host_profile_id is None
