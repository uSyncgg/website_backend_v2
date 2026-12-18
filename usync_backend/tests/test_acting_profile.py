import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core.db import AsyncSessionLocal
from app.models.brackets import BracketEvents, Brackets, MatchReports
from tests.support.accounts import Account, add_player_profile, create_account, create_staff
from tests.support.completed_events import open_event_issue
from tests.support.hosted_events import (
    HostedEvent,
    add_entry,
    add_event_admin,
    create_event,
    create_team,
    give_to,
    live_event,
    seed_and_publish,
)
from tests.support.listed_brackets import create_bracket
from tests.support.passes import add_tier, create_lan

# The acting profile: the profile an account acts as on an event, named in event issue logs,
# rulings, draft brackets, match reports and match chats. The event owner acts as the host profile
# (their oldest if the shown host isn't theirs), an event admin as the admin profile, a picked
# player as their picked profile. uSync staff with no profile on the event act as none.


async def dismissed_by(client: httpx.AsyncClient, event: HostedEvent, account: Account) -> Any:
    """Who the event issue log names for the account dismissing a help request."""

    issue_id = await open_event_issue(event)
    url = f"/brackets/{event.public_id}/issues/{issue_id}"
    dismissed = await client.post(f"{url}/dismiss", headers=account.headers)
    assert dismissed.status_code == 200, dismissed.text
    return dismissed.json()["closed"][0]["closedBy"]


async def ruled_by(client: httpx.AsyncClient, public_id: str, account: Account) -> Any:
    """Who the decision history names for the account's ruling on r0m0."""

    url = f"/brackets/{public_id}"
    award = {"action": "award", "scoreA": 2, "scoreB": 0}
    ruled = await client.post(f"{url}/matches/r0m0/ruling", json=award, headers=account.headers)
    assert ruled.status_code == 200, ruled.text
    decisions = await client.get(f"{url}/decisions", headers=account.headers)
    assert decisions.status_code == 200, decisions.text
    return decisions.json()[0]["by"]


async def draft_made_by(event: HostedEvent) -> uuid.UUID | None:
    async with AsyncSessionLocal() as db:
        return await db.scalar(
            select(Brackets.created_by_profile_id).where(Brackets.event_id == event.id)
        )


async def sent_as(client: httpx.AsyncClient, chat_id: str, account: Account) -> Any:
    sent = await client.post(
        f"/chats/{chat_id}/messages", json={"body": "gg"}, headers=account.headers
    )
    assert sent.status_code == 200, sent.text
    return sent.json()["senderProfileId"]


async def join_chat(client: httpx.AsyncClient, event: HostedEvent, account: Account) -> str:
    url = f"/brackets/{event.public_id}/matches/r0m0/chat/join"
    joined = await client.post(url, headers=account.headers)
    assert joined.status_code == 200, joined.text
    return str(joined.json()["id"])


async def last_message(client: httpx.AsyncClient, chat_id: str, account: Account) -> str:
    messages = await client.get(f"/chats/{chat_id}/messages", headers=account.headers)
    assert messages.status_code == 200, messages.text
    return str(messages.json()[-1]["body"])


# ---- running the event -----------------------------------------------------------


async def test_the_owner_acts_as_the_host_profile(client: httpx.AsyncClient):
    event, _ = await live_event(client)
    await add_player_profile(event.host)

    assert await dismissed_by(client, event, event.host) == event.host.username
    assert await ruled_by(client, event.public_id, event.host) == event.host.username
    assert await draft_made_by(event) == event.host.profile_id


async def test_an_owner_whose_shown_host_isnt_theirs_acts_as_their_oldest_profile(
    client: httpx.AsyncClient,
):
    event = await create_event()
    owner = await create_account("org")
    await add_player_profile(owner)
    await give_to(event, owner)

    assert await dismissed_by(client, event, owner) == owner.username


async def test_an_event_admin_acts_as_the_invited_profile(client: httpx.AsyncClient):
    event = await create_event(team_size=2)
    admin = await add_event_admin(client, event)
    entries = [await add_entry(event, await create_team(players=2)) for _ in range(4)]
    await seed_and_publish(client, event.public_id, [str(entry.id) for entry in entries], admin)

    assert await draft_made_by(event) == admin.profile_id
    assert await ruled_by(client, event.public_id, admin) == admin.username
    issue_id = await open_event_issue(event)
    claimed = await client.post(
        f"/brackets/{event.public_id}/issues/{issue_id}/claim", headers=admin.headers
    )
    assert claimed.status_code == 200, claimed.text
    queue = await client.get(f"/brackets/{event.public_id}/issues", headers=admin.headers)
    assert [issue["claimedBy"] for issue in queue.json()["open"]] == [admin.username]


async def test_staff_running_a_listed_lans_bracket_act_as_no_profile(client: httpx.AsyncClient):
    staff = await create_staff()
    lan = await create_lan()
    await add_tier(lan, requires_team=True, team_size=2)
    created = await create_bracket(client, staff, lan)
    assert created.status_code == 201, created.text
    public_id = created.json()["public_id"]
    for name in ("Alpha", "Bravo"):
        added = await client.post(
            f"/admin/passes/events/{lan.event_id}/bracket/entrants",
            json={"name": name, "gamertags": []},
            headers=staff.headers,
        )
        assert added.status_code == 201, added.text
    page = await client.get(f"/brackets/{public_id}", headers=staff.headers)
    seeds = [entrant["id"] for entrant in page.json()["entrants"]]
    await seed_and_publish(client, public_id, seeds, staff)
    async with AsyncSessionLocal() as db:
        event_id = (
            await db.execute(select(BracketEvents.id).where(BracketEvents.public_id == public_id))
        ).scalar_one()
    event = HostedEvent(event_id, public_id, staff, team_size=2, entry_fee_cents=None)

    assert await ruled_by(client, public_id, staff) is None
    assert await dismissed_by(client, event, staff) is None


# ---- match chats -----------------------------------------------------------------


@pytest.mark.usefixtures("fake_realtime")
async def test_the_owner_and_an_event_admin_chat_as_their_acting_profiles(
    client: httpx.AsyncClient,
):
    event, _ = await live_event(client)
    admin = await add_event_admin(client, event)

    owners_chat = await join_chat(client, event, event.host)
    admins_chat = await join_chat(client, event, admin)

    assert await last_message(client, admins_chat, admin) == (
        f"{admin.username} (Event Admin) joined the chat."
    )
    assert await sent_as(client, owners_chat, event.host) == str(event.host.profile_id)
    assert await sent_as(client, admins_chat, admin) == str(admin.profile_id)


@pytest.mark.usefixtures("fake_realtime")
async def test_a_picked_player_chats_as_their_picked_profile(client: httpx.AsyncClient):
    _, entries = await live_event(client)
    player = entries[0].team.players[1]
    chats = await client.get("/chats", headers=player.headers)
    [chat] = chats.json()

    assert await sent_as(client, chat["id"], player) == str(player.profile_id)


# ---- match reports ---------------------------------------------------------------


async def reported_by(entry_id: uuid.UUID) -> uuid.UUID | None:
    async with AsyncSessionLocal() as db:
        return await db.scalar(
            select(MatchReports.reported_by_profile_id).where(MatchReports.entry_id == entry_id)
        )


async def report(client: httpx.AsyncClient, event: HostedEvent, account: Account) -> None:
    reported = await client.post(
        f"/brackets/{event.public_id}/matches/r0m0/reports",
        json={"scoreA": 2, "scoreB": 1},
        headers=account.headers,
    )
    assert reported.status_code == 200, reported.text


async def test_a_picked_player_reports_as_their_picked_profile(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    player = entries[0].team.players[1]

    await report(client, event, player)

    assert await reported_by(entries[0].id) == player.profile_id


async def test_a_team_owner_who_isnt_picked_reports_as_their_player_profile(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=2)
    team = await create_team(players=3)
    entries = [await add_entry(event, team)]
    entries += [await add_entry(event, await create_team(players=2)) for _ in range(3)]
    picked = await client.put(
        f"/brackets/{event.public_id}/registration/players",
        json={"players": [player.profile_public_id for player in team.players[1:]]},
        headers=team.captain.headers,
    )
    assert picked.status_code == 200, picked.text
    await seed_and_publish(
        client, event.public_id, [str(entry.id) for entry in entries], event.host
    )

    await report(client, event, team.captain)

    assert await reported_by(entries[0].id) == team.captain.profile_id
