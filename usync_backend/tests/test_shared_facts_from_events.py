from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update

from app.core.db import AsyncSessionLocal
from app.models.brackets import BracketEvents, BracketMatches
from app.models.games import Games
from app.models.host_data import Events
from app.models.users import Profiles
from app.services import brackets
from app.services.sweeper import sweep_once
from tests.support.accounts import Account, add_player_profile, create_account, create_staff
from tests.support.completed_events import complete_event
from tests.support.event_records import spoil_bracket_copies, stored_event
from tests.support.hosted_events import (
    HostedEvent,
    Team,
    add_entry,
    assert_holds_no_money,
    cancel_as_staff,
    create_event,
    create_team,
    event_balance,
    live_event,
    report_score,
)
from tests.support.listed_brackets import create_bracket
from tests.support.money import fund_wallet
from tests.support.passes import add_tier, create_lan
from tests.support.wallets import WalletBalances, wallet_balances

# Money, match play and the background jobs take an event's shared facts from `events`. Until
# bracket_events loses its copies, each test makes them wrong first, so a read of one shows.

NOW = datetime.now(UTC)
PAST, FUTURE = NOW - timedelta(hours=1), NOW + timedelta(days=7)
WRONG_NAME = "Wrong name"


async def told(client: httpx.AsyncClient, account: Account) -> dict[str, Any]:
    """What the account was told, by notification type."""

    response = await client.get("/notifications", headers=account.headers)
    assert response.status_code == 200, response.text
    return {notification["type"]: notification["data"] for notification in response.json()}


def name_of(event: HostedEvent) -> str:
    return f"event-{event.public_id}"


async def register(client: httpx.AsyncClient, event: HostedEvent, team: Team) -> httpx.Response:
    return await client.post(
        f"/brackets/{event.public_id}/registration",
        json={
            "teamId": team.public_id,
            "players": [player.profile_public_id for player in team.players],
            "email": team.captain.email,
            "payMode": "team",
        },
        headers=team.captain.headers,
    )


# ---- cancelling --------------------------------------------------------------------


async def test_the_sweeper_cancels_by_the_events_start_time_and_cancellation(
    client: httpx.AsyncClient,
):
    started = await create_event(entry_fee_cents=1000, min_entrants=2, starts_at=PAST)
    upcoming = await create_event(entry_fee_cents=1000, min_entrants=2, starts_at=FUTURE)
    teams = [await create_team(), await create_team()]
    for event, team in zip((started, upcoming), teams, strict=True):
        await add_entry(event, team)
    await spoil_bracket_copies(
        started.id, name=WRONG_NAME, starts_at=FUTURE, cancelled_at=PAST, cancel_reason="host"
    )
    await spoil_bracket_copies(upcoming.id, starts_at=PAST)

    await sweep_once()

    assert await wallet_balances(client, teams[0].captain) == WalletBalances(deposited=2000)
    await assert_holds_no_money(started)
    about = {"event_id": started.public_id, "event_name": name_of(started)}
    notifications = await told(client, teams[0].captain)
    assert notifications["event_cancelled"] == about | {"reason": "min_entrants"}
    assert notifications["entry_refunded"] == about | {"amount_cents": 2000}
    assert await event_balance(upcoming) == 2000


async def test_a_cancelled_event_is_read_only_and_cancelling_again_does_nothing(
    client: httpx.AsyncClient,
):
    event, staff = await create_event(), await create_staff()
    first = await cancel_as_staff(client, event, staff)
    assert first.status_code == 200, first.text
    await spoil_bracket_copies(event.id, cancelled_at=None, cancel_reason=None)

    again = await cancel_as_staff(client, event, staff)
    entered = await register(client, event, await create_team())

    assert again.json() == first.json()
    assert (entered.status_code, entered.json()["detail"]) == (409, "This event was cancelled.")


async def test_an_event_without_a_host_is_cancelled_and_its_entrants_told(
    client: httpx.AsyncClient,
):
    by_sweeper = await create_event(entry_fee_cents=1000, min_entrants=2, starts_at=PAST)
    by_staff = await create_event(entry_fee_cents=1000)
    teams = [await create_team(), await create_team()]
    for event, team in zip((by_sweeper, by_staff), teams, strict=True):
        await add_entry(event, team)
        await remove_host(event)

    await sweep_once()
    cancelled = await cancel_as_staff(client, by_staff, await create_staff())

    assert cancelled.status_code == 200, cancelled.text
    for event, team in zip((by_sweeper, by_staff), teams, strict=True):
        await assert_holds_no_money(event)
        assert await wallet_balances(client, team.captain) == WalletBalances(deposited=2000)
        assert {"entry_refunded", "event_cancelled"} <= set(await told(client, team.captain))


async def remove_host(event: HostedEvent) -> None:
    """The host shown and the owner, as deleting their account would."""

    event_id = (await stored_event(event.public_id)).id
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(Events).where(Events.id == event_id).values(host_profile_id=None, user_id=None)
        )
    await spoil_bracket_copies(event.id, host_profile_id=None)


async def halo() -> int:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(Games.id).where(Games.key == "halo"))).scalar_one()


# ---- the host shown --------------------------------------------------------------------


async def test_the_events_host_cant_play_in_it_even_if_they_dont_own_it(client: httpx.AsyncClient):
    event, team = await create_event(team_size=2), await create_team(2)
    event_id = (await stored_event(event.public_id)).id
    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(Events)
            .where(Events.id == event_id)
            .values(host_profile_id=team.captain.profile_id)
        )

    entered = await register(client, event, team)

    assert entered.status_code == 409
    assert entered.json()["detail"].startswith("You're helping run this event")


async def test_an_owners_actions_are_logged_under_the_events_host(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    await report_score(client, event, entries[0], 2, 1)
    await report_score(client, event, entries[3], 0, 2)
    await add_player_profile(event.host)
    async with AsyncSessionLocal() as db:
        other_profile = (
            await db.execute(
                select(Profiles.id)
                .where(Profiles.account_id == event.host.id)
                .where(Profiles.id != event.host.profile_id)
            )
        ).scalar_one()
    await spoil_bracket_copies(event.id, host_profile_id=other_profile)
    url = f"/brackets/{event.public_id}/issues"
    [issue] = (await client.get(url, headers=event.host.headers)).json()["open"]

    dismissed = await client.post(f"{url}/{issue['id']}/dismiss", headers=event.host.headers)

    assert dismissed.json()["closed"][0]["closedBy"] == event.host.username


# ---- entry fees, payouts and the wallet ----------------------------------------------


async def test_entering_charges_the_events_team_size_and_names_the_event(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=2, entry_fee_cents=1000)
    await spoil_bracket_copies(event.id, name=WRONG_NAME, team_size=1, game_id=await halo())
    team = await create_team(2)
    await fund_wallet(team.captain, deposited_cents=5000)

    entered = await register(client, event, team)

    assert entered.status_code == 200, entered.text
    assert await wallet_balances(client, team.captain) == WalletBalances(deposited=3000)
    assert (await told(client, team.captain))["entry_fee_paid"]["event_name"] == name_of(event)
    history = await client.get("/wallet/history", headers=team.captain.headers)
    assert history.status_code == 200, history.text
    assert history.json()["items"][0]["eventName"] == name_of(event)


async def test_a_player_cant_enter_two_events_with_the_same_start(client: httpx.AsyncClient):
    first = await create_event(starts_at=FUTURE)
    second = await create_event(starts_at=FUTURE)
    later = await create_event(starts_at=FUTURE + timedelta(hours=1))
    team = await create_team(2)
    await add_entry(first, team)
    await spoil_bracket_copies(first.id, name=WRONG_NAME, starts_at=FUTURE + timedelta(hours=1))

    clashing, entered = await register(client, second, team), await register(client, later, team)

    assert clashing.status_code == 409
    assert f"is playing in {name_of(first)}, which starts at the same time" in clashing.text
    assert entered.status_code == 200, entered.text


async def test_the_events_host_is_paid_unless_the_event_is_cancelled(client: httpx.AsyncClient):
    event = await create_event(team_size=1, entry_fee_cents=1000, host_cut_bps=1000)
    entries = [await add_entry(event, await create_team(1)) for _ in range(2)]
    await complete_event(event, entries)
    wrong_host = await create_account("host")
    await spoil_bracket_copies(
        event.id,
        name=WRONG_NAME,
        host_profile_id=wrong_host.profile_id,
        cancelled_at=PAST,
        cancel_reason="host",
    )

    await sweep_once()

    # The 2000 event pool, less uSync's 5%, then the host's 10%.
    assert await wallet_balances(client, event.host) == WalletBalances(earnings=190)
    assert await wallet_balances(client, wrong_host) == WalletBalances()
    about = {"event_id": event.public_id, "event_name": name_of(event)}
    assert (await told(client, event.host))["host_payout"] == about | {"amount_cents": 190}
    winner = await told(client, entries[0].team.captain)
    assert winner["prize_paid"] == about | {"amount_cents": 1710, "placement": 1}


# ---- deleting an account ---------------------------------------------------------------


async def test_a_host_cant_delete_their_account_with_an_unfinished_event(
    client: httpx.AsyncClient,
):
    event = await create_event(entry_fee_cents=1000)
    team = await create_team()
    await add_entry(event, team)
    await spoil_bracket_copies(
        event.id,
        name=WRONG_NAME,
        host_profile_id=None,
        cancelled_at=PAST,
        cancel_reason="host",
    )

    by_host = await client.delete("/users/me", headers=event.host.headers)
    by_payer = await client.delete("/users/me", headers=team.captain.headers)

    assert (by_host.status_code, by_payer.status_code) == (409, 409)
    assert f"hosting events that haven't finished: {name_of(event)}." in by_host.text
    assert f"fees for events that haven't finished: {name_of(event)}." in by_payer.text


async def test_a_hosts_events_count_towards_how_many_they_can_have(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(brackets, "MAX_EVENTS_PER_HOST", 1)
    event = await create_event()
    await spoil_bracket_copies(event.id, host_profile_id=None)

    another = await client.post(
        "/brackets",
        json={
            "hostProfile": event.host.profile_public_id,
            "name": "Friday Cup",
            "eventType": "tournament",
            "game": "rocket_league",
            "format": "single_elim",
            "teamSize": "4v4",
            "bestOf": 3,
            "startsAt": "2030-01-01T18:00:00Z",
        },
        headers=event.host.headers,
    )

    assert another.status_code == 409, another.text
    assert another.json()["detail"] == "A profile can have up to 1 events."


# ---- matches -----------------------------------------------------------------------------


async def test_match_play_names_the_event_and_waits_for_its_start(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    await spoil_bracket_copies(event.id, name=WRONG_NAME, starts_at=PAST, no_show_minutes=0)
    first, second = entries[0], entries[3]

    no_show = await client.post(
        f"/brackets/{event.public_id}/matches/r0m0/no-show", headers=first.team.captain.headers
    )
    await report_score(client, event, first, 2, 1)
    await report_score(client, event, second, 0, 2)

    assert (no_show.status_code, no_show.json()["detail"]) == (
        409,
        "No-shows can't be reported yet.",
    )
    assert (await told(client, second.team.captain))["opponent_reported"]["event_name"] == name_of(
        event
    )
    assert (await told(client, event.host))["issue_opened"]["event_name"] == name_of(event)
    chats = await client.get("/chats", headers=first.team.captain.headers)
    assert [chat["subtitle"] for chat in chats.json()] == [f"{name_of(event)} · R0M0"]


@pytest.mark.parametrize(
    ("event_type", "wrong_type", "raised"), [("league", "lan", 0), ("tournament", "league", 2)]
)
async def test_a_leagues_matches_get_a_week_before_they_count_as_stalled(
    client: httpx.AsyncClient, event_type: str, wrong_type: str, raised: int
):
    event, _ = await live_event(client, event_type=event_type)
    await spoil_bracket_copies(event.id, event_type=wrong_type)
    async with AsyncSessionLocal.begin() as db:
        await db.execute(update(BracketMatches).values(ready_at=PAST - timedelta(hours=1)))

    await sweep_once()

    queue = await client.get(f"/brackets/{event.public_id}/issues", headers=event.host.headers)
    assert len(queue.json()["open"]) == raised


async def test_a_listed_lans_bracket_takes_the_events_team_size(client: httpx.AsyncClient):
    staff, lan = await create_staff(), await create_lan()
    await add_tier(lan, requires_team=True, team_size=2)
    created = await create_bracket(client, staff, lan)
    assert created.status_code == 201, created.text
    async with AsyncSessionLocal() as db:
        bracket_id = (await db.execute(select(BracketEvents.id))).scalar_one()
    await spoil_bracket_copies(bracket_id, team_size=1)

    added = await client.post(
        f"/admin/passes/events/{lan.event_id}/bracket/entrants",
        json={"name": "Alpha", "gamertags": ["one", "two"]},
        headers=staff.headers,
    )

    assert added.status_code in (200, 201), added.text
    assert added.json()["team_size"] == 2
