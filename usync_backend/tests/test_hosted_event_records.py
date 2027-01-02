import asyncio
import re
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from app.core.db import AsyncSessionLocal
from app.models.brackets import BracketEvents
from app.models.host_data import Events
from app.models.pass_orders import EventPassTiers
from app.models.wallet import LedgerAccounts
from app.services.event_money import auto_cancel_due
from tests.support.accounts import Account, add_player_profile, create_account, create_staff
from tests.support.event_records import is_stored, stored_bracket, stored_event, stored_lan
from tests.support.fake_openai import FakeOpenAI
from tests.support.hosted_events import (
    add_entry,
    add_event_admin,
    cancel_as_host,
    cancel_as_staff,
    create_event,
    create_team,
    event_page,
    post_event,
    posted,
)
from tests.support.listed_brackets import create_bracket
from tests.support.listings import create_league_parent
from tests.support.locks import requests_waiting, rows_held
from tests.support.passes import Lan, add_tier, create_lan
from tests.support.responses import assert_refused_for, json_object

# Every hosted event is one event in `events`, next to its bracket. Nothing in the API shows its
# path or its owner yet, so these tests read the stored rows.


async def path_of(public_id: str) -> str:
    path = (await stored_event(public_id)).path
    assert path is not None
    return path


# ---- creating --------------------------------------------------------------------


async def test_a_new_hosted_event_is_owned_by_the_hosts_account(client: httpx.AsyncClient):
    host = await create_account("host")

    public_id = await posted(client, host, description="Bring snacks.")

    event = await stored_event(public_id)
    assert event.user_id == host.id
    assert event.host_profile_id == host.profile_id
    assert (event.event_type, event.hosting) == ("tournament", "hosted")
    assert (event.name, event.description) == ("Friday Cup", "Bring snacks.")
    assert event.starts_at == datetime(2030, 1, 1, 18, tzinfo=UTC)
    assert event.team_size == 4
    assert event.path == "/friday-cup"
    assert event.external_url is None


async def test_the_facts_of_an_event_with_a_bracket_are_stored_once(client: httpx.AsyncClient):
    host = await create_account("host")
    hosted = await posted(client, host, eventType="lan")
    edits = {"name": "Saturday Cup", "description": "Doors at 9.", "venue": "Toledo, OH"}
    for method, url, body in (
        ("PATCH", f"/brackets/{hosted}", edits),
        ("POST", f"/brackets/{hosted}/delays", {"startsAt": "2030-01-02T18:00:00Z"}),
        ("POST", f"/brackets/{hosted}/cancel", None),
    ):
        changed = await client.request(method, url, json=body, headers=host.headers)
        assert changed.status_code == 200, changed.text
    _, staff_built = await create_staff_built_bracket(client, host)

    for public_id in (hosted, staff_built):
        bracket = await stored_bracket(public_id)
        # A LAN's venue is on lan_events.
        assert bracket["venue"] == ""
        assert not set(bracket) & {
            "name",
            "event_type",
            "host_profile_id",
            "game_id",
            "starts_at",
            "team_size",
            "description",
            "cancelled_at",
            "cancel_reason",
            "listed_lan_id",
        }


async def test_a_leagues_venue_stays_on_its_bracket(client: httpx.AsyncClient):
    event = await create_event(event_type="league", venue="Online")

    edited = await client.patch(
        f"/brackets/{event.public_id}", json={"venue": "Testville"}, headers=event.host.headers
    )

    assert (edited.status_code, edited.json()["venue"]) == (200, "Testville")


async def test_a_hosted_lan_has_its_venue_but_no_coordinates(client: httpx.AsyncClient):
    host = await create_account("host")

    public_id = await posted(client, host, eventType="lan", venue="Columbus, OH")

    lan = await stored_lan((await stored_event(public_id)).id)
    assert lan is not None
    assert (lan.location, lan.lat, lan.long) == ("Columbus, OH", None, None)


async def test_hosted_events_arent_in_the_listings(client: httpx.AsyncClient):
    host = await create_account("host")
    staff = await create_staff()
    for event_type in ("lan", "tournament"):
        await posted(client, host, eventType=event_type)
    # Can't be posted for now, so it's stored, and create_event stores Call of Duty events.
    await create_event(name="Friday Cup", event_type="league")

    everywhere = [
        await client.get(url, headers=staff.headers)
        for url in (
            "/events/lans/Rocket League",
            "/events/all_lans",
            "/events/leagues/Rocket League",
            "/events/leagues/Call of Duty",
            "/events/Rocket League/verified",
            "/events/Call of Duty/verified",
            "/admin/events",
        )
    ]

    assert all(response.status_code == 200 for response in everywhere)
    assert all("friday-cup" not in response.text.lower() for response in everywhere)
    assert all("Friday Cup" not in response.text for response in everywhere)
    # Only the LAN and the tournament have a page on the site.
    sitemap = (await client.get("/sitemap.xml")).text
    assert sitemap.count("friday-cup") == 2
    assert (sitemap.count("/lans/friday-cup"), sitemap.count("/tournaments/friday-cup")) == (1, 1)


async def test_an_event_that_cant_be_created_leaves_nothing_behind(client: httpx.AsyncClient):
    host = await create_account("host")

    # The host's wallet can't cover the prize, which is only found out after the event is added.
    refused = await post_event(
        client, host, prizeFunding="guaranteed", guaranteeCents=10_000, payoutStructure=[10_000]
    )

    assert refused.status_code == 409, refused.text
    async with AsyncSessionLocal() as db:
        assert (await db.scalars(select(Events.id))).all() == []


@pytest.mark.parametrize("name", [" ", "\t"])
async def test_a_blank_name_is_refused(client: httpx.AsyncClient, name: str):
    host = await create_account("host")
    public_id = await posted(client, host)

    created = await post_event(client, host, name=name)
    renamed = await client.patch(
        f"/brackets/{public_id}", json={"name": name}, headers=host.headers
    )

    assert (created.status_code, renamed.status_code) == (422, 422)


# ---- paths -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "path"),
    [
        ("  Friday: Night -- Cup #3!  ", "/friday-night-cup-3"),
        ("Café Décisif", "/cafe-decisif"),
    ],
)
async def test_a_path_is_made_from_the_name(client: httpx.AsyncClient, name: str, path: str):
    host = await create_account("host")

    assert await path_of(await posted(client, host, name=name)) == path


@pytest.mark.parametrize("event_type", ["tournament", "lan"])
async def test_a_second_event_with_the_same_name_gets_a_suffix(
    client: httpx.AsyncClient, event_type: str
):
    host = await create_account("host")

    first = await path_of(await posted(client, host, eventType=event_type))
    second = await path_of(await posted(client, host, eventType=event_type))

    assert first == "/friday-cup"
    assert re.fullmatch(r"/friday-cup-[a-z0-9]{5}", second)


async def test_events_with_the_same_name_can_be_created_at_the_same_time(
    client: httpx.AsyncClient,
):
    hosts = [await create_account("host") for _ in range(4)]

    public_ids = await asyncio.gather(*(posted(client, host) for host in hosts))

    paths = [await path_of(public_id) for public_id in public_ids]
    assert len(set(paths)) == 4
    assert "/friday-cup" in paths


async def test_a_hosted_lan_never_takes_a_listed_lans_path(client: httpx.AsyncClient):
    host = await create_account("host")
    await create_lan(path="/friday-cup")

    path = await path_of(await posted(client, host, eventType="lan"))

    assert path.startswith("/friday-cup-")


@pytest.mark.parametrize("name", ["All", "Call of Duty Tournaments"])
async def test_a_reserved_path_gets_a_suffix(client: httpx.AsyncClient, name: str):
    host = await create_account("host")

    path = await path_of(await posted(client, host, name=name))

    assert re.fullmatch(r"/(all|call-of-duty-tournaments)-[a-z0-9]{5}", path)


@pytest.mark.parametrize("name", ["🏆🏆", "!!!", "大会"])
async def test_a_name_with_no_letters_for_a_path_still_gets_one(
    client: httpx.AsyncClient, name: str
):
    host = await create_account("host")

    path = await path_of(await posted(client, host, name=name))

    assert re.fullmatch(r"/tournament-[a-z0-9]{5}", path)


async def test_a_second_league_with_the_same_name_gets_a_suffix():
    # Leagues can't be posted for now, so these are stored the way posting one stored them.
    first = await create_event(name="Friday Cup", event_type="league")
    second = await create_event(name="Friday Cup", event_type="league")

    assert await path_of(first.public_id) == "/friday-cup"
    assert re.fullmatch(r"/friday-cup-[a-z0-9]{5}", await path_of(second.public_id))


# Prod has both.
@pytest.mark.parametrize("slash", ["", "/"])
async def test_a_leagues_path_avoids_its_games_league_parents(slash: str):
    await create_league_parent(
        name="Friday Leagues", game="Call of Duty", path=f"{slash}friday-cup"
    )
    await create_league_parent(
        name="Saturday Leagues", game="Rocket League", path=f"{slash}saturday-cup"
    )

    clashing = await create_event(name="Friday Cup", event_type="league")
    other_game = await create_event(name="Saturday Cup", event_type="league")

    assert (await path_of(clashing.public_id)).startswith("/friday-cup-")
    assert await path_of(other_game.public_id) == "/saturday-cup"


# ---- editing and cancelling ------------------------------------------------------


async def test_edits_and_delays_reach_the_event_but_keep_its_path(client: httpx.AsyncClient):
    host = await create_account("host")
    public_id = await posted(client, host, eventType="lan")

    edited = await client.patch(
        f"/brackets/{public_id}",
        json={"name": " Saturday Cup ", "description": " Doors at 9. ", "venue": "Toledo, OH"},
        headers=host.headers,
    )
    delayed = await client.post(
        f"/brackets/{public_id}/delays",
        json={"startsAt": "2030-01-02T18:00:00Z"},
        headers=host.headers,
    )

    assert (edited.status_code, delayed.status_code) == (200, 200)
    event = await stored_event(public_id)
    assert (event.name, event.description) == ("Saturday Cup", " Doors at 9. ")
    assert event.starts_at == datetime(2030, 1, 2, 18, tzinfo=UTC)
    assert event.path == "/friday-cup"
    lan = await stored_lan(event.id)
    assert lan is not None
    assert lan.location == "Toledo, OH"


async def test_a_refused_new_name_changes_nothing_and_says_why(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
):
    event = await create_event(name="Friday Cup", description="Doors at 8.")
    admin = await add_event_admin(client, event)

    async def rename(name: str | None) -> httpx.Response:
        return await client.patch(
            f"/brackets/{event.public_id}",
            json={"name": name, "description": "Doors at 9."},
            headers=admin.headers,
        )

    assert_refused_for(await rename(None), {"name": "Give the event a name."})
    fake_openai.flags_everything = True
    flagged = json_object(await rename("Rude Cup"), 422)

    [problem] = flagged["detail"]
    assert (problem["loc"], problem["msg"]) == (
        ["body", "name"],
        "This event name is not allowed. Please choose another.",
    )
    page = await event_page(client, event)
    assert (page["name"], page["description"]) == ("Friday Cup", "Doors at 8.")


async def test_a_cancelled_event_has_the_reason_on_its_event(client: httpx.AsyncClient):
    by_host = await create_event()
    by_staff = await create_event()

    assert (await cancel_as_host(client, by_host)).status_code == 200
    cancelled = await cancel_as_staff(client, by_staff, await create_staff())
    assert cancelled.status_code == 200

    event = await stored_event(by_host.public_id)
    assert event.cancelled_at is not None
    assert event.cancel_reason == "host"
    assert (await stored_event(by_staff.public_id)).cancel_reason == "admin"


async def test_the_sweeper_cancels_an_event_but_skips_an_event_in_use(
    client: httpx.AsyncClient,
):
    event = await create_event(
        entry_fee_cents=500, min_entrants=2, starts_at=datetime.now(UTC) - timedelta(minutes=1)
    )
    stored = await stored_event(event.public_id)

    async with AsyncSessionLocal() as request, AsyncSessionLocal() as sweeper:
        await request.execute(
            select(Events.id).where(Events.id == stored.id).with_for_update(key_share=True)
        )
        assert await auto_cancel_due(sweeper) == 0
    async with AsyncSessionLocal.begin() as sweeper:
        assert await auto_cancel_due(sweeper) == 1

    assert (await stored_event(event.public_id)).cancel_reason == "min_entrants"


# ---- deleting --------------------------------------------------------------------


@pytest.mark.parametrize("event_type", ["lan", "tournament"])
async def test_deleting_a_hosted_event_deletes_all_of_it(
    client: httpx.AsyncClient, event_type: str
):
    host = await create_account("host")
    public_id = await posted(client, host, eventType=event_type)
    event_id = (await stored_event(public_id)).id
    cancelled = await client.post(f"/brackets/{public_id}/cancel", headers=host.headers)
    assert cancelled.status_code == 200, cancelled.text

    deleted = await client.delete(f"/brackets/{public_id}", headers=host.headers)

    assert deleted.status_code == 204, deleted.text
    assert await is_stored(event_id, public_id) == (False, False)
    assert await stored_lan(event_id) is None


async def test_an_event_with_ledger_entries_cant_be_deleted(client: httpx.AsyncClient):
    event = await create_event(entry_fee_cents=500)
    await add_entry(event, await create_team())
    event_id = (await stored_event(event.public_id)).id
    assert (await cancel_as_host(client, event)).status_code == 200

    refused = await client.delete(f"/brackets/{event.public_id}", headers=event.host.headers)

    assert refused.status_code == 409, refused.text
    assert await is_stored(event_id, event.public_id) == (True, True)


async def add_hosted_tier(event_id: uuid.UUID) -> None:
    async with AsyncSessionLocal.begin() as db:
        db.add(
            EventPassTiers(
                event_id=event_id,
                host_email="host@example.com",
                tier_name="Spectator",
                price_cents=2500,
                team_size=1,
            )
        )


async def test_passes_that_never_sold_dont_stop_an_event_being_deleted(client: httpx.AsyncClient):
    event = await create_event()
    event_id = (await stored_event(event.public_id)).id
    await add_hosted_tier(event_id)
    assert (await cancel_as_host(client, event)).status_code == 200

    deleted = await client.delete(f"/brackets/{event.public_id}", headers=event.host.headers)

    assert deleted.status_code == 204, deleted.text
    assert await is_stored(event_id, event.public_id) == (False, False)


async def test_deleting_a_host_profile_deletes_its_free_events_and_keeps_the_rest(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    await add_player_profile(host)
    paid = await posted(
        client,
        host,
        entryFeeCents=500,
        prizeFunding="entry_funded",
        hostCutBps=0,
        payoutStructure=[10_000],
    )
    await open_event_pool(paid)
    with_passes = await posted(client, host, name="With passes")
    free_lan = await posted(client, host, name="Free", eventType="lan")
    listed_lan, staff_built = await create_staff_built_bracket(client, host)
    free_id = (await stored_event(free_lan)).id
    with_passes_id = (await stored_event(with_passes)).id
    await add_hosted_tier(with_passes_id)
    for public_id in (paid, with_passes, free_lan, staff_built):
        cancelled = await client.post(f"/brackets/{public_id}/cancel", headers=host.headers)
        assert cancelled.status_code == 200, cancelled.text

    deleted = await client.delete("/users/me/profiles/host", headers=host.headers)

    assert deleted.status_code == 200, deleted.text
    assert await is_stored(free_id, free_lan) == (False, False)
    # Its passes never sold.
    assert await is_stored(with_passes_id, with_passes) == (False, False)
    assert await is_stored(listed_lan.event_id, staff_built) == (False, False)
    kept = await stored_event(paid)
    assert (kept.host_profile_id, kept.user_id) == (None, None)


async def test_staff_cancelling_an_event_as_it_first_takes_money_need_money_access(
    client: httpx.AsyncClient,
):
    event = await create_event()
    event_id = (await stored_event(event.public_id)).id
    staff = await create_staff(can_manage_money=False)

    # The payment has the event locked, so the cancel can't judge its money until it's in.
    async with rows_held(select(Events).where(Events.id == event_id)):
        cancelling = asyncio.create_task(cancel_as_staff(client, event, staff))
        await requests_waiting(1)
        await open_event_pool(event.public_id)
    refused = await cancelling

    assert refused.status_code == 403, refused.text
    assert (await stored_event(event.public_id)).cancelled_at is None


async def test_an_admin_invite_still_shows_once_its_event_has_no_host(client: httpx.AsyncClient):
    host, player = await create_account("host"), await create_account()
    await add_player_profile(host)
    public_id = await posted(client, host, admins=[player.profile_public_id])
    await open_event_pool(public_id)
    cancelled = await client.post(f"/brackets/{public_id}/cancel", headers=host.headers)
    assert cancelled.status_code == 200, cancelled.text
    deleted = await client.delete("/users/me/profiles/host", headers=host.headers)
    assert deleted.status_code == 200, deleted.text

    [invite] = (await client.get("/brackets/admin-invites", headers=player.headers)).json()

    assert invite["eventId"] == public_id
    # The frontend always shows a name, so the event's stands in.
    assert invite["host"] == {
        "type": "host",
        "username": "Friday Cup",
        "public_id": "",
        "profile_picture": None,
    }
    accepted = await client.post(
        f"/brackets/admin-invites/{invite['id']}", json={"accept": True}, headers=player.headers
    )
    assert (accepted.status_code, accepted.json()) == (200, [])


async def test_deleting_a_staff_built_bracket_keeps_the_listed_lan(client: httpx.AsyncClient):
    host = await create_account("host")
    lan, public_id = await create_staff_built_bracket(client, host)

    deleted = await client.delete(f"/brackets/{public_id}", headers=(await create_staff()).headers)

    assert deleted.status_code == 204, deleted.text
    assert await stored_lan(lan.event_id) is not None
    assert await is_stored(lan.event_id, public_id) == (True, False)


async def create_staff_built_bracket(client: httpx.AsyncClient, host: Account) -> tuple[Lan, str]:
    lan = await create_lan(host=host)
    await add_tier(lan, requires_team=True, team_size=4)
    created = await create_bracket(client, await create_staff(), lan)
    assert created.status_code == 201, created.text
    return lan, created.json()["public_id"]


async def open_event_pool(public_id: str) -> None:
    """Makes it an event that held money, so its ledger accounts have to stay."""

    async with AsyncSessionLocal.begin() as db:
        bracket_id = await db.scalar(
            select(BracketEvents.id).where(BracketEvents.public_id == public_id)
        )
        db.add(LedgerAccounts(type="event_pool", event_id=bracket_id))
