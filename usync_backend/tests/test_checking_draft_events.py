import asyncio
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.models.host_data import Events
from app.models.users import UsersParent
from app.services import event_limit
from tests.support.accounts import add_player_profile, create_account, turn_off_bracket_hosting
from tests.support.event_drafts import (
    HOSTED_LAN,
    LISTED_CONVENTION,
    LISTED_LAN,
    LISTED_TOURNAMENT,
    age_draft,
    check_draft,
    draft_of,
    draft_problems,
    publish,
    publish_draft,
    save,
    start_draft,
    start_outdated_draft,
    without_address,
)
from tests.support.fake_openai import FakeOpenAI
from tests.support.hosted_events import GUARANTEED, admin_invites, hosted_events
from tests.support.locks import requests_waiting, rows_held, table_held
from tests.support.money import fund_wallet
from tests.support.responses import assert_refused, json_list, json_object
from tests.support.tournaments import CALL_OF_DUTY
from tests.support.wallets import WalletBalances, wallet_balances

# A host finding out what's wrong with a Draft Event before publishing it.


async def test_a_host_hears_everything_missing_from_a_draft(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_draft(client, host, hosting="listed", eventType="convention")

    assert await draft_problems(client, host, draft_id) == {
        "errors": [
            {"field": "hostProfile", "message": "Pick a host profile to post this event from."},
            {"field": "name", "message": "Give the event a name."},
            {"field": "startsAt", "message": "Add when the event starts."},
            {"field": "externalUrl", "message": "Add the link to where the event is run."},
            {
                "field": "entryFeeCents",
                "message": "Add the entry fee per player, or 0 if it's free.",
            },
            {"field": "address", "message": "Add where the event is held."},
            {"field": "endDate", "message": "Pick the event's last day."},
        ],
        "refusals": [],
    }


HOSTED_TOURNAMENT = without_address(HOSTED_LAN) | CALL_OF_DUTY | {"eventType": "tournament"}
NOTHING_WRONG: dict[str, Any] = {"errors": [], "refusals": []}
OVER_LIMIT = "An account can have up to 0 published events."
HOSTING_OFF = "Bracket hosting is turned off for this profile."


@pytest.mark.parametrize(
    "form",
    [LISTED_TOURNAMENT, LISTED_LAN, LISTED_CONVENTION, HOSTED_TOURNAMENT, HOSTED_LAN],
    ids=["listed tournament", "listed LAN", "convention", "hosted tournament", "hosted LAN"],
)
async def test_a_draft_ready_to_publish_has_no_problems(
    client: httpx.AsyncClient, form: dict[str, Any]
):
    host = await create_account("host")
    draft_id = await draft_of(client, host, form)

    assert await draft_problems(client, host, draft_id) == NOTHING_WRONG

    await publish(client, host, draft_id)


WRONG_FOR_ANY = {"name": " ", "startsAt": "2020-01-01T18:00:00Z", "teamSize": "4v3", "bestOf": 2}
WRONG_WHEN_LISTED = WRONG_FOR_ANY | {
    "hosting": "listed",
    "endDate": "2019-01-01",
    "timezone": "America/New_York",
    "regions": ["ALL", "NA"],
    "prizeCents": 100,
    # Its type refuses it now.
    "externalUrl": "http://example.gg",
}
WRONG_WHEN_HOSTED = WRONG_FOR_ANY | {
    "hosting": "hosted",
    "finalBestOf": 2,
    "minEntrants": 8,
    "maxEntrants": 4,
    "prizeFunding": "guaranteed",
    "guaranteeCents": 150,
    # Two problems with the one field.
    "payoutStructure": [2_000, 3_000],
    "admins": ["nobody", "someone-else"],
    "signupForm": {"questions": [{"label": ""}]},
}


@pytest.mark.parametrize("event_type", [None, "tournament", "lan", "convention", "league"])
@pytest.mark.parametrize(
    "form",
    [
        {},
        WRONG_FOR_ANY,
        {"hosting": "listed"},
        WRONG_WHEN_LISTED,
        {"hosting": "hosted"},
        WRONG_WHEN_HOSTED,
    ],
    ids=["no kind", "no kind, wrong", "listed", "listed, wrong", "hosted", "hosted, wrong"],
)
async def test_a_check_finds_what_publishing_is_refused_for(
    client: httpx.AsyncClient, form: dict[str, Any], event_type: str | None
):
    host = await create_account("host")
    of_type = {} if event_type is None else {"eventType": event_type}
    draft_id = await start_outdated_draft(host, form | of_type)

    problems = await draft_problems(client, host, draft_id)

    refused = json_object(await publish_draft(client, host, draft_id), 422)
    assert problems == {"errors": refused["errors"], "refusals": []}


async def test_each_admin_who_cant_be_invited_has_a_field_of_their_own(client: httpx.AsyncClient):
    host, fine = await create_account("host"), await create_account()
    own_player = await add_player_profile(host)
    picks = [own_player.profile_public_id, fine.profile_public_id, "nobody"]
    draft_id = await draft_of(client, host, HOSTED_LAN | {"admins": picks})

    assert await draft_problems(client, host, draft_id) == {
        "errors": [
            {
                "field": f"admins.{own_player.profile_public_id}",
                "message": "You already run this event.",
            },
            {"field": "admins.nobody", "message": "Player not found."},
        ],
        "refusals": [],
    }


async def test_what_isnt_about_a_field_is_reported_along_with_what_is(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(event_limit, "MAX_EVENTS_PER_ACCOUNT", 0)
    host = await create_account("host")
    await turn_off_bracket_hosting(host)
    draft_id = await draft_of(client, host, HOSTED_LAN | {"bestOf": 2})

    assert await draft_problems(client, host, draft_id) == {
        "errors": [{"field": "bestOf", "message": "Best of has to be odd."}],
        "refusals": [HOSTING_OFF, OVER_LIMIT],
    }


async def test_a_refusal_is_reported_when_the_form_is_fine(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    host = await create_account("host")
    await turn_off_bracket_hosting(host)
    hosted = await draft_of(client, host, HOSTED_LAN)
    listed = await draft_of(client, host, LISTED_TOURNAMENT)

    assert await draft_problems(client, host, hosted) == {"errors": [], "refusals": [HOSTING_OFF]}
    assert await draft_problems(client, host, listed) == NOTHING_WRONG

    monkeypatch.setattr(event_limit, "MAX_EVENTS_PER_ACCOUNT", 0)
    assert await draft_problems(client, host, listed) == {"errors": [], "refusals": [OVER_LIMIT]}


async def test_a_profile_the_account_cant_post_from_is_reported_with_the_rest(
    client: httpx.AsyncClient,
):
    host, other = await create_account("host"), await create_account("host")
    form = HOSTED_LAN | {"hostProfile": other.profile_public_id, "bestOf": 2}
    draft_id = await start_draft(client, host, **form)

    assert await draft_problems(client, host, draft_id) == {
        "errors": [{"field": "bestOf", "message": "Best of has to be odd."}],
        "refusals": ["Post events from a host profile."],
    }


async def test_checking_a_draft_changes_nothing(client: httpx.AsyncClient, fake_openai: FakeOpenAI):
    host, admin = await create_account("host"), await create_account()
    await fund_wallet(host, deposited_cents=15_000)
    form = HOSTED_LAN | GUARANTEED | {"admins": [admin.profile_public_id]}
    draft_id = await draft_of(client, host, form)
    await age_draft(draft_id, days=20)
    before = json_list(await client.get("/event-drafts", headers=host.headers))

    assert await draft_problems(client, host, draft_id) == NOTHING_WRONG

    # Its last edit included, so its 30 days don't restart.
    assert json_list(await client.get("/event-drafts", headers=host.headers)) == before
    assert await wallet_balances(client, host) == WalletBalances(deposited=15_000)
    assert await hosted_events(client, host) == []
    assert await admin_invites(client, admin) == []
    assert fake_openai.moderation_calls == 0


async def test_a_refused_name_or_a_short_wallet_only_shows_up_when_publishing(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
):
    host = await create_account("host")
    fake_openai.flags_everything = True
    draft_id = await draft_of(client, host, HOSTED_LAN | GUARANTEED)

    assert await draft_problems(client, host, draft_id) == NOTHING_WRONG

    assert (await publish_draft(client, host, draft_id)).status_code == 422
    fake_openai.flags_everything = False
    assert (await publish_draft(client, host, draft_id)).status_code == 409


async def test_a_check_doesnt_wait_for_whoever_has_the_account_locked(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await draft_of(client, host, LISTED_TOURNAMENT)

    # As publishing does, for as long as moderation takes.
    async with rows_held(select(UsersParent).where(UsersParent.id == host.id)):
        async with asyncio.timeout(5):
            assert await draft_problems(client, host, draft_id) == NOTHING_WRONG


async def test_a_draft_that_goes_during_its_check_isnt_described(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await draft_of(client, host, LISTED_TOURNAMENT)

    async with asyncio.TaskGroup() as requests, table_held(Events):
        check = requests.create_task(check_draft(client, host, draft_id))
        await requests_waiting(1)
        deleted = await client.delete(f"/event-drafts/{draft_id}", headers=host.headers)
        assert deleted.status_code == 204, deleted.text

    assert_refused(check.result(), 404, "Draft event not found.")


async def test_another_account_cant_check_a_draft(client: httpx.AsyncClient):
    host, other = await create_account("host"), await create_account("host")
    draft_id = await draft_of(client, host, LISTED_TOURNAMENT)

    assert_refused(await check_draft(client, other, draft_id), 404, "Draft event not found.")


async def test_a_draft_can_be_checked_as_often_as_saved(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_draft(client, host)

    saved = await save(client, host, draft_id, bestOf=3)
    checked = await check_draft(client, host, draft_id)

    assert checked.headers["X-RateLimit-Limit"] == saved.headers["X-RateLimit-Limit"]
