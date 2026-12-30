import asyncio
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core import clock
from app.models.users import UsersParent
from app.services import event_limit
from tests.support.accounts import add_profile, create_account
from tests.support.fake_openai import FakeOpenAI
from tests.support.hosted_events import event_page, post_event, posted
from tests.support.listings import create_league_parent
from tests.support.locks import requests_waiting, rows_held
from tests.support.passes import create_lan
from tests.support.responses import assert_refused, assert_refused_for, json_object
from tests.support.tournaments import ONLY_CALL_OF_DUTY

ROCKET_LEAGUE = {"game": "rocket_league"}


@pytest.mark.parametrize(
    ("settings", "detail"),
    [
        ({"game": "halo"}, "Pick which Halo game."),
        ({"game": "halo", "gameTitle": "black_ops_7"}, "Pick which Halo game."),
        (
            ROCKET_LEAGUE | {"gameMode": "hardpoint"},
            "Rocket League doesn't have modes to pick from yet.",
        ),
        ({"format": "ladder"}, "Pick one of the bracket formats offered."),
    ],
    ids=[
        "game needs a game title",
        "game title from another game",
        "game mode for a game without modes",
        "unknown format",
    ],
)
async def test_an_event_with_impossible_game_details_is_refused(
    client: httpx.AsyncClient, settings: dict[str, Any], detail: str
):
    host = await create_account("host")

    refused = await post_event(client, host, eventType="lan", **settings)

    assert_refused(refused, 422, detail)


async def test_an_event_cant_be_posted_from_a_player_profile(client: httpx.AsyncClient):
    player = await create_account("player")

    refused = await post_event(client, player)

    assert_refused(refused, 403, "Post events from a host profile.")


async def test_an_account_can_only_have_so_many_published_events(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(event_limit, "MAX_EVENTS_PER_ACCOUNT", 3)
    host = await create_account("host")
    venue = await add_profile(host, "venue")
    await create_lan(owner=host, host=venue)
    await create_lan(owner=host)
    await posted(client, host)

    refused = await post_event(client, host)

    assert_refused(refused, 409, "An account can have up to 3 published events.")
    await posted(client, await create_account("host"))


async def test_events_posted_at_once_cant_pass_the_event_limit(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(event_limit, "MAX_EVENTS_PER_ACCOUNT", 1)
    host = await create_account("host")

    async with asyncio.TaskGroup() as requests:
        async with rows_held(select(UsersParent).where(UsersParent.id == host.id)):
            tries = [requests.create_task(post_event(client, host)) for _ in range(2)]
            await requests_waiting(2)

    assert sorted(each.result().status_code for each in tries) == [200, 409]


async def test_cancelled_events_and_league_parents_dont_count_toward_the_event_limit(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(event_limit, "MAX_EVENTS_PER_ACCOUNT", 1)
    host = await create_account("host")
    await create_lan(host=host, cancelled_at=clock.now())
    await create_league_parent(
        owner=host, name="Friday Leagues", game="Rocket League", path="/friday-leagues"
    )
    cancelled = await client.post(
        f"/brackets/{await posted(client, host)}/cancel", headers=host.headers
    )
    assert cancelled.status_code == 200, cancelled.text

    await posted(client, host)


async def test_a_created_event_shows_its_game_game_title_and_team_size_by_name(
    client: httpx.AsyncClient,
):
    host = await create_account("host")

    public_id = await posted(
        client,
        host,
        eventType="lan",
        game="halo",
        gameTitle="halo_combat_evolved",
        teamSize="2v2",
    )

    page = await event_page(client, public_id)
    assert (page["game"], page["gameTitle"], page["teamSize"]) == (
        "Halo",
        "Halo: Combat Evolved",
        "2v2",
    )


async def test_every_problem_with_a_new_event_is_reported_at_once_on_its_field(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
):
    host = await create_account("host")

    refused = await post_event(
        client,
        host,
        name="  ",
        eventType="lan",
        venue=" ",
        format="ladder",
        game="call_of_duty",
        teamSize="4v3",
        bestOf=2,
        finalBestOf=4,
        minEntrants=16,
        maxEntrants=8,
        entryFeeCents=50,
        prizeFunding="guaranteed",
        guaranteeCents=150,
        payoutStructure=[5_000],
    )

    assert_refused_for(
        refused,
        {
            "name": "Give the event a name.",
            "venue": "Add where the LAN is held.",
            "format": "Pick one of the bracket formats offered.",
            "gameTitle": "Pick which Call of Duty game.",
            "gameMode": "Pick a game mode this game offers.",
            "ruleset": "Pick one of the rulesets offered for this game.",
            "teamSize": "Both sides need the same team size.",
            "bestOf": "Best of has to be odd.",
            "finalBestOf": "Finals need an odd best of.",
            "minEntrants": "The minimum can't be more than the maximum.",
            "entryFeeCents": "Entry fees are $1.00 to $500.00 per player.",
            "guaranteeCents": "A guaranteed prize is a whole number of dollars.",
            "payoutStructure": "The payout percentages have to add up to 100%.",
        },
    )
    assert fake_openai.moderation_calls == 0


ENTRY_FUNDED = {"prizeFunding": "entry_funded", "entryFeeCents": 500, "payoutStructure": [10_000]}


@pytest.mark.parametrize(
    ("settings", "field", "message"),
    [
        (
            {"eventType": "lan", "game": "chess"},
            "game",
            "Pick one of the supported games.",
        ),
        ({"game": "halo", "gameTitle": "halo_3"}, "game", ONLY_CALL_OF_DUTY),
        (
            ROCKET_LEAGUE | {"eventType": "lan", "gameTitle": "halo_3"},
            "gameTitle",
            "Rocket League doesn't have titles to pick from.",
        ),
        (
            ROCKET_LEAGUE | {"eventType": "lan", "ruleset": "cdl"},
            "ruleset",
            "Rocket League doesn't have rulesets to pick from yet.",
        ),
        (
            {
                "game": "call_of_duty",
                "gameMode": "hardpoint",
                "ruleset": "codagent_mw4",
            },
            "gameTitle",
            "Pick which Call of Duty game.",
        ),
        (
            {"format": "groups_double_elim", "maxEntrants": 4},
            "format",
            "Pick one of the bracket formats offered.",
        ),
        (
            {"entryFeeCents": 500},
            "prizeFunding",
            "Choose how the prize is paid: guaranteed by you, or from the entry fees.",
        ),
        (
            ENTRY_FUNDED | {"entryFeeCents": 0},
            "entryFeeCents",
            "A prize paid from entry fees needs an entry fee.",
        ),
        (
            ENTRY_FUNDED | {"payments": {"enabled": True}},
            "entryFeeCents",
            "An event can take wallet entry fees or sell passes, not both.",
        ),
        (
            ENTRY_FUNDED | {"payoutStructure": None},
            "payoutStructure",
            "Pay between 1 and 16 places.",
        ),
        (
            ENTRY_FUNDED | {"payoutStructure": [4_000, 6_000]},
            "payoutStructure",
            "A place can't be paid more than the place above it.",
        ),
        (
            ENTRY_FUNDED | {"payoutStructure": [9_950, 50]},
            "payoutStructure",
            "Every paid place gets at least 1% of the prize pool, in whole hundredths of a percent.",
        ),
    ],
    ids=[
        "unknown game",
        "tournament for another game",
        "game title for a game without titles",
        "ruleset for a game without rulesets",
        "ruleset of a game title that wasn't picked",
        "format only for listed events",
        "entry fee without a prize",
        "entry-funded prize without an entry fee",
        "entry fee and passes",
        "no payout structure",
        "lower place paid more",
        "place paid too little",
    ],
)
async def test_a_single_problem_with_a_new_event_is_reported_on_its_field(
    client: httpx.AsyncClient, settings: dict[str, Any], field: str, message: str
):
    host = await create_account("host")

    refused = await post_event(client, host, **settings)

    assert_refused_for(refused, {field: message})


async def test_an_offensive_event_name_is_refused_on_the_name(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
):
    host = await create_account("host")
    fake_openai.flags_everything = True

    refused = await post_event(client, host)

    assert_refused_for(refused, {"name": "This event name is not allowed. Please choose another."})


async def test_every_problem_with_an_events_new_money_settings_is_reported_at_once(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    public_id = await posted(client, host)

    refused = await client.patch(
        f"/brackets/{public_id}",
        json={"entryFeeCents": 50, "prizeFunding": "guaranteed", "payoutStructure": [10_000]},
        headers=host.headers,
    )

    assert_refused_for(
        refused,
        {
            "entryFeeCents": "Entry fees are $1.00 to $500.00 per player.",
            "guaranteeCents": "A guaranteed prize is a whole number of dollars.",
        },
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("startsAt", "9999-12-31T23:59:59-05:00"),
        ("startsAt", "0001-01-01T00:00:00+05:00"),
        ("startsAt", "9999-12-31T23:59:59"),
        ("name", "Friday\x00Cup"),
        ("format", "single\x00elim"),
        ("restrictions", ["NA\x00only"]),
        ("signupForm", {"questions": [{"label": "Region\x00"}]}),
        ("payments", {"tiers": [{"name": "VIP\x00"}]}),
    ],
)
async def test_a_value_the_database_cant_hold_is_refused_on_its_field(
    client: httpx.AsyncClient, field: str, value: object
):
    host = await create_account("host")

    refused = json_object(await post_event(client, host, **{field: value}), 422)

    assert {problem["loc"][1] for problem in refused["detail"]} == {field}


async def test_posting_an_event_ignores_unknown_fields_inside_its_forms(client: httpx.AsyncClient):
    host = await create_account("host")

    await posted(
        client,
        host,
        signupForm={"questions": [{"label": "Region", "extra": 1}], "extra": 1},
        payments={"tiers": [{"name": "VIP", "extra": 1}], "extra": 1},
    )


async def test_a_league_cant_be_posted(client: httpx.AsyncClient):
    host = await create_account("host")

    refused = await post_event(client, host, eventType="league")

    assert_refused_for(refused, {"eventType": "Leagues can't be posted yet."})
