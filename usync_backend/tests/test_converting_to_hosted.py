import asyncio
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.models.host_data import Events
from tests.support.accounts import (
    Account,
    add_player_profile,
    create_account,
    turn_off_bracket_hosting,
)
from tests.support.converting import (
    TOURNAMENT_PAGE,
    conversion_form,
    convert,
    listed_tournament,
    show_images,
)
from tests.support.event_drafts import LISTED_CONVENTION, LISTED_LAN
from tests.support.event_records import stored_bracket
from tests.support.fake_openai import FakeOpenAI
from tests.support.hosted_events import (
    HostedEvent,
    create_team,
    event_page,
    register,
    seed_and_publish,
)
from tests.support.listings import create_league
from tests.support.locks import requests_waiting, rows_held
from tests.support.notifications import notifications
from tests.support.responses import assert_refused, assert_refused_for, json_object
from tests.support.whole_events import cancel

# An event owner converting their listed event to hosted. Who may, and in which stages, is in
# test_event_permissions.py and test_event_stages.py.

LAN_PAGE = "/events/lans/friday-cup/information"
CALL_OF_DUTY = {"game": "call_of_duty", "gameTitle": "black_ops_7"}


async def hosted_events(client: httpx.AsyncClient, host: Account) -> list[str]:
    """The public ids of the hosted events the account runs."""

    page = json_object(await client.get("/brackets/hosting", headers=host.headers))
    return [event["id"] for event in page["events"]]


async def test_a_converted_tournament_keeps_what_every_event_has_and_drops_what_was_listed(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
):
    host = await create_account("host")
    event_id = await listed_tournament(
        client,
        host,
        description="Bring a pad.",
        game="halo",
        gameTitle="halo_combat_evolved",
        platform="console_only",
    )
    await show_images(event_id)
    listed = json_object(await client.get(TOURNAMENT_PAGE))
    moderated = fake_openai.moderation_calls
    form = conversion_form(host, gameTitle="halo_3", teamSize="4v4", bestOf=7)

    converted = json_object(await convert(client, event_id, host, form))

    public_id = converted["bracketPublicId"]
    assert converted == {
        "id": event_id,
        "hosting": "hosted",
        "path": "/friday-cup",
        "bracketPublicId": public_id,
    }
    assert json_object(await client.get(TOURNAMENT_PAGE)) == listed | {
        "hosting": "hosted",
        "bracket_public_id": public_id,
        "stage": "registration",
        "url": f"https://www.usync.gg/brackets/{public_id}",
        "game_title": "Halo 3",
        "team_size": "4v4",
        "best_of": 7,
        # Left out of the form, so it's what publishing gives, not what was listed.
        "platform": "pc_allowed",
        "regions": [],
        "skills": [],
    }
    assert fake_openai.moderation_calls == moderated
    assert await notifications(client, host) == {}


async def test_the_form_sets_how_a_converted_event_is_run(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)
    signup_form = {
        "playerFields": ["Epic ID"],
        "questions": [{"label": "Region", "type": "text", "options": "", "required": True}],
    }
    settings = {
        "format": "double_elim",
        "bestOf": 5,
        "finalBestOf": 7,
        "minEntrants": 4,
        "maxEntrants": 16,
        "restrictions": ["No smurfs"],
        "platform": "console_only",
        "noShowMinutes": 15,
        "signupForm": signup_form,
    }

    converted = json_object(
        await convert(client, event_id, host, conversion_form(host, **settings))
    )

    page = await event_page(client, converted["bracketPublicId"], host)
    assert {field: page[field] for field in settings} == settings
    assert (page["hostProfile"], page["teamSize"], page["isEventOwner"]) == (
        host.profile_public_id,
        "2v2",
        True,
    )


async def test_teams_find_enter_and_play_a_converted_tournament(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await listed_tournament(client, host, **CALL_OF_DUTY)
    form = conversion_form(
        host, gameTitle="black_ops_7", gameMode="hardpoint", ruleset="cdl", teamSize="2v2"
    )

    public_id = json_object(await convert(client, event_id, host, form))["bracketPublicId"]

    found = await client.get(
        "/brackets/discover", params={"game": "call_of_duty", "type": "tournament"}
    )
    assert [event["id"] for event in json_object(found)["events"]] == [public_id]
    assert await hosted_events(client, host) == [public_id]
    event = HostedEvent(
        id=uuid.UUID((await stored_bracket(public_id))["id"]),
        public_id=public_id,
        name="Friday Cup",
        host=host,
        team_size=2,
        entry_fee_cents=None,
    )
    for _ in range(2):
        entered = json_object(await register(client, event, await create_team()))
    seeds = [entrant["id"] for entrant in entered["entrants"]]
    _, published = await seed_and_publish(client, event, seeds, host)
    assert (published["stage"], list(published["bracket"]["matches"])) == ("live", ["r0m0"])


# ---- what can't convert ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("form", "page", "reason"),
    [
        (LISTED_LAN, LAN_PAGE, "LANs can't be converted to hosted yet."),
        (
            LISTED_CONVENTION,
            LAN_PAGE,
            "uSync can't host a convention, so it can't be converted to hosted.",
        ),
        (
            {"entryFeeCents": 500},
            TOURNAMENT_PAGE,
            "Events with an entry fee or a prize can't be converted to hosted yet.",
        ),
        (
            {"prizeCents": 100_000, "prizeBasis": "entrant_based"},
            TOURNAMENT_PAGE,
            "Events with an entry fee or a prize can't be converted to hosted yet.",
        ),
    ],
    ids=["LAN", "convention", "entry fee", "prize"],
)
async def test_an_event_that_cant_convert_yet_stays_listed(
    client: httpx.AsyncClient, form: dict[str, Any], page: str, reason: str
):
    host = await create_account("host")
    event_id = await listed_tournament(client, host, **form)
    listed = json_object(await client.get(page))

    # Before anything about the form, so the host doesn't fix it for nothing.
    refused = await convert(client, event_id, host, {})

    assert_refused(refused, 409, reason)
    assert json_object(await client.get(page)) == listed
    assert await hosted_events(client, host) == []


async def test_a_league_cant_convert(client: httpx.AsyncClient):
    owner = await create_account("host")
    league_id = await create_league(
        owner=owner,
        name="Autumn League",
        path="/autumn-league",
        game="Halo",
        url="https://example.com",
        team_size="4v4",
        seasonality="Fall",
        region="NA",
    )
    page = "/events/leagues/Halo/autumn-league/information"
    listed = json_object(await client.get(page))

    refused = await convert(client, league_id, owner, conversion_form(owner))

    assert_refused(refused, 409, "Leagues can't be converted to hosted yet.")
    assert json_object(await client.get(page)) == listed


# ---- what's wrong with the form --------------------------------------------------------


@pytest.mark.parametrize(
    ("game", "form", "problems"),
    [
        (
            CALL_OF_DUTY | {"gameMode": "hardpoint"},
            {},
            {
                "hostProfile": "Pick a host profile to post this event from.",
                "teamSize": "Pick a team size.",
                "format": "Pick one of the bracket formats offered.",
                "bestOf": "Pick a best of.",
                "gameTitle": "Pick which Call of Duty game.",
                "gameMode": "Pick a game mode this game offers.",
                "ruleset": "Pick one of the rulesets offered for this game.",
            },
        ),
        (
            {},
            {
                "teamSize": "4v3",
                "format": "ladder",
                "bestOf": 2,
                "finalBestOf": 4,
                "minEntrants": 16,
                "maxEntrants": 8,
                "gameTitle": "halo_3",
                "ruleset": "cdl",
            },
            {
                "hostProfile": "Pick a host profile to post this event from.",
                "teamSize": "Both sides need the same team size.",
                "format": "Pick one of the bracket formats offered.",
                "bestOf": "Best of has to be odd.",
                "finalBestOf": "Finals need an odd best of.",
                "minEntrants": "The minimum can't be more than the maximum.",
                "gameTitle": "Rocket League doesn't have titles to pick from.",
                "ruleset": "Rocket League doesn't have rulesets to pick from yet.",
            },
        ),
    ],
    ids=["empty, though the listing has a title and mode", "wrong"],
)
async def test_every_problem_with_the_form_is_reported_at_once(
    client: httpx.AsyncClient,
    game: dict[str, Any],
    form: dict[str, Any],
    problems: dict[str, str],
):
    host = await create_account("host")
    event_id = await listed_tournament(client, host, **game)
    listed = json_object(await client.get(TOURNAMENT_PAGE))

    refused = await convert(client, event_id, host, form)

    assert_refused_for(refused, problems)
    assert json_object(await client.get(TOURNAMENT_PAGE)) == listed
    assert await hosted_events(client, host) == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", "Saturday Cup"),
        ("description", "Bring a pad."),
        ("startsAt", "2030-02-01T18:00:00Z"),
        ("game", "halo"),
        ("eventType", "tournament"),
        # Until converting takes money and admins, so nobody thinks they were set.
        ("entryFeeCents", 500),
        ("admins", []),
        ("payments", {"enabled": True}),
        ("signupForm", {"playerFeilds": []}),
    ],
)
async def test_a_field_the_form_doesnt_have_is_refused(
    client: httpx.AsyncClient, field: str, value: object
):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)

    refused = json_object(
        await convert(client, event_id, host, conversion_form(host, **{field: value})), 422
    )

    [problem] = refused["detail"]
    assert (problem["type"], problem["loc"][:2]) == ("extra_forbidden", ["body", field])
    assert json_object(await client.get(TOURNAMENT_PAGE))["hosting"] == "listed"


@pytest.mark.parametrize("whose", ["another host's", "a player profile"])
async def test_the_host_must_be_one_of_the_owners_host_profiles(
    client: httpx.AsyncClient, whose: str
):
    host = await create_account("host")
    profile = (
        await create_account("host")
        if whose == "another host's"
        else await add_player_profile(host)
    )
    event_id = await listed_tournament(client, host)
    listed = json_object(await client.get(TOURNAMENT_PAGE))

    refused = await convert(client, event_id, host, conversion_form(profile))

    assert_refused(refused, 403, "Post events from a host profile.")
    assert json_object(await client.get(TOURNAMENT_PAGE)) == listed


async def test_a_host_with_bracket_hosting_off_cant_convert(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)
    listed = json_object(await client.get(TOURNAMENT_PAGE))
    await turn_off_bracket_hosting(host)

    refused = await convert(client, event_id, host, conversion_form(host))

    assert_refused(refused, 403, "Bracket hosting is turned off for this profile.")
    assert json_object(await client.get(TOURNAMENT_PAGE)) == listed


# ---- at the same time ------------------------------------------------------------------


async def test_converting_twice_at_once_makes_one_hosted_event(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)

    tabs = await asyncio.gather(
        *(convert(client, event_id, host, conversion_form(host)) for _ in range(2))
    )

    first, second = sorted(tabs, key=lambda tab: tab.status_code)
    public_id = json_object(first)["bracketPublicId"]
    assert_refused(second, 409, "This event is already hosted on uSync.")
    assert await hosted_events(client, host) == [public_id]


async def test_an_event_cancelled_as_its_owner_converts_it_is_never_half_converted(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    first_to_cancel = await listed_tournament(client, host, name="Cancelled First")
    first_to_convert = await listed_tournament(client, host, name="Converted First")

    async def converting(event_id: str) -> httpx.Response:
        return await convert(client, event_id, host, conversion_form(host))

    async def cancelling(event_id: str) -> httpx.Response:
        return await cancel(client, event_id, host)

    cancelled, refused = await in_turn(first_to_cancel, cancelling, converting)
    converted, cancelled_after = await in_turn(first_to_convert, converting, cancelling)

    json_object(cancelled)
    assert_refused(
        refused,
        409,
        "This event was cancelled, so it can't be converted to hosted. Post a new event instead.",
    )
    page = json_object(await client.get("/events/tournaments/cancelled-first/information"))
    assert (page["hosting"], page["stage"]) == ("listed", "cancelled")
    public_id = json_object(converted)["bracketPublicId"]
    assert json_object(cancelled_after)["id"] == public_id
    page = json_object(await client.get("/events/tournaments/converted-first/information"))
    assert (page["hosting"], page["stage"]) == ("hosted", "cancelled")


async def in_turn(
    event_id: str,
    first: Callable[[str], Awaitable[httpx.Response]],
    second: Callable[[str], Awaitable[httpx.Response]],
) -> list[httpx.Response]:
    """Both requests at the same time, with the first one getting the event first."""

    async with rows_held(select(Events).where(Events.id == event_id)):
        ahead = asyncio.ensure_future(first(event_id))
        await requests_waiting(1)
        behind = asyncio.ensure_future(second(event_id))
        await requests_waiting(2)
    return list(await asyncio.gather(ahead, behind))
