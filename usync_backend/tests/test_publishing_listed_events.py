import asyncio
from typing import Any

import httpx
import pytest

from app.services import event_limit
from tests.support.accounts import Account, create_account
from tests.support.event_drafts import (
    LISTED,
    LISTED_CONVENTION,
    LISTED_LAN,
    LISTED_TOURNAMENT,
    pick_first_match,
    publish_draft,
    save,
    start_draft,
    start_outdated_draft,
)
from tests.support.event_images import DEFAULT_BANNER, LAN_HEADER, OTHER_HEADER
from tests.support.fake_nominatim import CONVENTION_CENTER_ADDRESS
from tests.support.fake_openai import FakeOpenAI
from tests.support.hosted_events import posted
from tests.support.information_pages import TOURNAMENT_PAGE
from tests.support.passes import create_lan
from tests.support.responses import assert_refused, assert_refused_for, json_list, json_object
from tests.support.tournaments import ONLY_CALL_OF_DUTY, make_older_tournament

# A host publishing a Draft Event as a listed event, which is live right away.


async def ready_draft(client: httpx.AsyncClient, host: Account, form: dict[str, Any]) -> str:
    return await start_draft(client, host, **{"hostProfile": host.profile_public_id} | form)


async def ready_outdated_draft(host: Account, form: dict[str, Any]) -> str:
    return await start_outdated_draft(host, {"hostProfile": host.profile_public_id} | form)


async def publish(client: httpx.AsyncClient, host: Account, form: dict[str, Any]) -> dict[str, Any]:
    draft_id = await ready_draft(client, host, form)
    return json_object(await publish_draft(client, host, draft_id))


async def refusal(client: httpx.AsyncClient, form: dict[str, Any]) -> httpx.Response:
    host = await create_account("host")
    return await publish_draft(client, host, await ready_draft(client, host, form))


async def test_a_published_tournament_shows_what_its_host_posted(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await ready_draft(
        client,
        host,
        LISTED_TOURNAMENT
        | {
            "description": "Bring a pad.",
            "gameMode": "hardpoint",
            "platform": "console_only",
            "entryFeeCents": 60_000,
            "prizeCents": 100_000,
            "prizeBasis": "entrant_based",
        },
    )

    published = json_object(await publish_draft(client, host, draft_id))

    assert published == {
        "id": draft_id,
        "hosting": "listed",
        "path": "/friday-cup",
        "bracketPublicId": None,
    }
    page = json_object(await client.get("/events/tournaments/friday-cup/information"))
    assert page == {
        "event_id": draft_id,
        "hosting": "listed",
        "bracket_public_id": None,
        "name": "Friday Cup",
        "description": "Bring a pad.",
        "details": ["Bring a pad.", "3v3"],
        "fee_details": ["$600.00 per player", "$1,000.00 prize pool, based on entrants"],
        "staff_fee_details": [],
        "host": {
            "type": "host",
            "username": host.username,
            "public_id": host.profile_public_id,
            "profile_picture": None,
        },
        "has_owner": True,
        "game": "Call of Duty",
        "game_title": "Black Ops 7",
        "game_mode": "Hardpoint",
        "platform": "console_only",
        "team_size": "3v3",
        "best_of": 5,
        "regions": ["NA", "EU"],
        "skills": ["Amateur"],
        "starts_at": "2030-01-05T03:00:00Z",
        "end_date": None,
        "timezone": None,
        "entry_fee_cents": 60_000,
        "entry_fee_text": None,
        "prize_text": None,
        "prize_cents": 100_000,
        "prize_basis": "entrant_based",
        "url": "https://example.gg/friday-cup",
        "header_img": OTHER_HEADER,
        "banner_img": DEFAULT_BANNER,
        "header_img_is_default": True,
        "verified": False,
        "stage": "upcoming",
        "path": "/friday-cup",
        "seo_title": "Friday Cup - Call of Duty",
        "seo_description": "3v3 Call of Duty tournament, January 4, 2030. Bring a pad.",
    }


@pytest.mark.parametrize(
    ("picked", "shown"), [({}, None), ({"gameMode": "hardpoint"}, "Hardpoint")]
)
async def test_a_listed_tournament_can_leave_out_its_game_mode(
    client: httpx.AsyncClient, picked: dict[str, str], shown: str | None
):
    host = await create_account("host")

    await publish(client, host, LISTED_TOURNAMENT | picked)

    page = json_object(await client.get("/events/tournaments/friday-cup/information"))
    assert page["game_mode"] == shown


async def test_a_published_lan_is_listed_right_away(client: httpx.AsyncClient):
    host = await create_account("host")
    # So the sitemap is cached without the LAN.
    assert "friday-cup" not in (await client.get("/sitemap.xml")).text

    published = await publish(
        client,
        host,
        LISTED_LAN
        | {
            "description": "Bring a pad.\n\nDoors open at 9.",
            "entryFeeCents": 2_500,
            "prizeCents": 100_000,
            "prizeBasis": "guaranteed",
        },
    )

    [listed] = json_list(await client.get("/events/lans/Halo"))
    assert listed == {
        "event_id": published["id"],
        "name": "Friday Cup",
        # As at the venue, where it's still the 4th when it starts.
        "date": "January 4 - 6, 2030",
        "location": "Columbus, OH",
        "details": ["Bring a pad.", "Doors open at 9.", "4v4"],
        "fee_details": ["$25.00 per player", "$1,000.00 prize pool, guaranteed"],
        "url": "https://example.gg/friday-cup",
        "header_img": LAN_HEADER,
        "banner_img": DEFAULT_BANNER,
        "header_img_is_default": True,
        "verified": False,
        "stage": "upcoming",
        "archived": False,
        "path": "/friday-cup",
        "lat": 39.9702,
        "long": -83.0007,
        "pin_is_approximate": False,
        "game": "Halo",
        "seo_title": "Friday Cup - Halo",
        "seo_description": "4v4 Halo LAN in Columbus, OH, January 4 - 6, 2030."
        " Bring a pad. Doors open at 9.",
        "usync_pass": False,
    }
    page = json_object(await client.get("/events/lans/friday-cup/information"))
    assert page == listed | {
        "host": {
            "type": "host",
            "username": host.username,
            "public_id": host.profile_public_id,
            "profile_picture": None,
        },
        "has_owner": True,
        "hosting": "listed",
        "bracket_public_id": None,
        "passes_on_sale": False,
        "team_size": "4v4",
        "staff_fee_details": [],
        "entry_fee_cents": 2_500,
        "entry_fee_text": None,
        "prize_cents": 100_000,
        "prize_basis": "guaranteed",
        "prize_text": None,
    }
    assert "/lans/friday-cup" in (await client.get("/sitemap.xml")).text


async def test_a_lan_usync_listed_shows_only_its_own_details(client: httpx.AsyncClient):
    lan = await create_lan(
        owner=await create_account("host"),
        description="Moved here from its staff-built bracket.",
        team_size=4,
        details=["Teams of four"],
        fee_details=["$100 per team"],
    )

    page = json_object(await client.get(f"/events/lans/{lan.slug}/information"))

    assert (page["details"], page["fee_details"]) == (["Teams of four"], ["$100 per team"])
    assert page["staff_fee_details"] == ["$100 per team"]


async def test_a_published_convention_has_no_game_or_team_size(client: httpx.AsyncClient):
    host = await create_account("host")

    # Left over from when the draft was a LAN.
    draft_id = await ready_outdated_draft(
        host, LISTED_CONVENTION | {"game": "chess", "teamSize": "12v12", "bestOf": 99}
    )
    await pick_first_match(client, host, draft_id, CONVENTION_CENTER_ADDRESS)
    json_object(await publish_draft(client, host, draft_id))

    [page] = json_list(await client.get("/events/lans/Conventions"))
    assert (page["event_id"], page["game"]) == (draft_id, "Conventions")
    assert (page["details"], page["fee_details"]) == ([], ["Free entry"])


async def test_a_published_draft_is_gone(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await ready_draft(client, host, LISTED_TOURNAMENT)

    # At once, so both could read the draft before either deletes it.
    tries = await asyncio.gather(*(publish_draft(client, host, draft_id) for _ in range(2)))

    assert sorted(response.status_code for response in tries) == [200, 404]
    assert json_list(await client.get("/event-drafts", headers=host.headers)) == []
    assert_refused(await publish_draft(client, host, draft_id), 404, "Draft event not found.")


async def test_events_with_the_same_name_get_their_own_paths(client: httpx.AsyncClient):
    host = await create_account("host")

    first, second = [await publish(client, host, LISTED_TOURNAMENT) for _ in range(2)]

    assert first["path"] == "/friday-cup"
    assert second["path"].startswith("/friday-cup-")


async def test_fields_that_dont_fit_a_listed_tournament_are_ignored(client: httpx.AsyncClient):
    host = await create_account("host")
    hosted_only = {
        "format": "ladder",
        "ruleset": "cdl",
        "finalBestOf": 4,
        "minEntrants": 16,
        "maxEntrants": 8,
        "prizeFunding": "guaranteed",
        "guaranteeCents": 150,
        "admins": ["not-a-profile"],
    }
    lan_only = {"address": "x" * 301, "city": "x" * 301}
    draft_id = await ready_outdated_draft(
        host,
        LISTED_TOURNAMENT
        | hosted_only
        | lan_only
        | {"noShowMinutes": 9_999, "renamedField": "old"},
    )

    json_object(await publish_draft(client, host, draft_id))


LISTED_MISSING = {
    "hostProfile": "Pick a host profile to post this event from.",
    "name": "Give the event a name.",
    "startsAt": "Add when the event starts.",
    "externalUrl": "Add the link to where the event is run.",
    "entryFeeCents": "Add the entry fee per player, or 0 if it's free.",
}
IN_PERSON_MISSING = LISTED_MISSING | {
    "address": "Add where the event is held.",
    "endDate": "Pick the event's last day.",
}
CONVENTION_MISSING = IN_PERSON_MISSING | {
    "entryFeeCents": "Add the price per person, or 0 if it's free.",
}
PLAYED_MISSING = {"game": "Pick one of the supported games.", "teamSize": "Pick a team size."}


@pytest.mark.parametrize(
    ("form", "problems"),
    [
        ({"hosting": "listed"}, LISTED_MISSING | {"eventType": "Pick what type of event this is."}),
        (
            {"hosting": "listed", "eventType": "league"},
            LISTED_MISSING | {"eventType": "Leagues can't be posted yet."},
        ),
        (
            {"hosting": "listed", "eventType": "tournament", "regions": [], "skills": []},
            LISTED_MISSING
            | PLAYED_MISSING
            | {
                "bestOf": "Pick a best of.",
                "regions": "Pick at least one region.",
                "skills": "Add at least one skill level.",
            },
        ),
        (
            {"hosting": "listed", "eventType": "lan", "address": " "},
            IN_PERSON_MISSING | PLAYED_MISSING,
        ),
        ({"hosting": "listed", "eventType": "convention"}, CONVENTION_MISSING),
    ],
    ids=["no type", "league", "tournament", "LAN", "convention"],
)
async def test_every_missing_field_is_reported_at_once(
    client: httpx.AsyncClient, form: dict[str, Any], problems: dict[str, str]
):
    host = await create_account("host")
    draft_id = await start_draft(client, host, **form)

    refused = await publish_draft(client, host, draft_id)

    assert_refused_for(refused, problems)


async def test_every_wrong_field_is_reported_at_once(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
):
    host = await create_account("host")
    draft_id = await ready_outdated_draft(
        host,
        LISTED_TOURNAMENT
        | {
            "name": "   ",
            "startsAt": "2020-01-01T18:00:00Z",
            "gameTitle": "halo_3",
            "gameMode": "slayer",
            "teamSize": "4v3",
            "bestOf": 2,
            "regions": ["ALL", "NA"],
            "prizeCents": 100,
            "externalUrl": "http://example.gg",
        },
    )
    before = json_object(await client.get(f"/event-drafts/{draft_id}", headers=host.headers))

    refused = await publish_draft(client, host, draft_id)

    assert_refused_for(
        refused,
        {
            "name": "Give the event a name.",
            "startsAt": "This start time has already passed. Pick a later one.",
            "gameTitle": "Pick which Call of Duty game.",
            "gameMode": "Pick a game mode this game offers.",
            "teamSize": "Both sides need the same team size.",
            "bestOf": "Best of has to be odd.",
            "regions": "Pick either all regions or specific ones, not both.",
            "prizeBasis": "Pick whether the prize pool is guaranteed or based on entrants.",
            "externalUrl": "The saved external url isn't accepted any more. Enter it again.",
        },
    )
    assert fake_openai.moderation_calls == 0
    after = json_object(await client.get(f"/event-drafts/{draft_id}", headers=host.headers))
    assert after == before


@pytest.mark.parametrize(
    ("form", "field", "message"),
    [
        (
            LISTED_LAN | {"endDate": "2030-01-03"},
            "endDate",
            "The event can't end before the day it starts.",
        ),
        (LISTED_LAN | {"game": "chess"}, "game", "Pick one of the supported games."),
        (LISTED_LAN | {"teamSize": "4v3"}, "teamSize", "Both sides need the same team size."),
        (
            LISTED_CONVENTION | {"prizeBasis": "guaranteed"},
            "prizeCents",
            "Add how much the prize pool is.",
        ),
    ],
)
async def test_a_field_that_doesnt_fit_the_rest_is_refused(
    client: httpx.AsyncClient, form: dict[str, Any], field: str, message: str
):
    assert_refused_for(await refusal(client, form), {field: message})


async def test_a_link_that_has_since_become_too_long_is_refused(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await ready_outdated_draft(
        host, LISTED_TOURNAMENT | {"externalUrl": "https://example.gg/" + "x" * 2048}
    )

    refused = await publish_draft(client, host, draft_id)

    assert_refused_for(
        refused, {"externalUrl": "The saved external url isn't accepted any more. Enter it again."}
    )


async def test_a_lan_can_end_the_day_it_starts(client: httpx.AsyncClient):
    host = await create_account("host")

    await publish(client, host, LISTED_LAN | {"endDate": "2030-01-04"})

    page = json_object(await client.get("/events/lans/friday-cup/information"))
    assert page["date"] == "January 4, 2030"


async def test_an_offensive_name_is_refused(client: httpx.AsyncClient, fake_openai: FakeOpenAI):
    fake_openai.flags_everything = True

    refused = await refusal(client, LISTED_TOURNAMENT)

    assert_refused_for(refused, {"name": "This event name is not allowed. Please choose another."})


async def test_listed_events_count_toward_the_event_limit(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(event_limit, "MAX_EVENTS_PER_ACCOUNT", 2)
    host = await create_account("host")
    await posted(client, host)
    await publish(client, host, LISTED_TOURNAMENT)

    # The limit comes before what's wrong with the draft.
    refused = await publish_draft(client, host, await ready_draft(client, host, LISTED))

    assert_refused(refused, 409, "An account can have up to 2 published events.")


# ---- tournaments -----------------------------------------------------------------------


async def test_a_listed_tournament_keeps_its_last_day_and_timezone(client: httpx.AsyncClient):
    host = await create_account("host")

    await publish(
        client, host, LISTED_TOURNAMENT | {"endDate": "2030-01-05", "timezone": "America/New_York"}
    )

    page = json_object(await client.get(TOURNAMENT_PAGE))
    assert (page["end_date"], page["timezone"]) == ("2030-01-05", "America/New_York")
    assert page["seo_description"] == "3v3 Call of Duty tournament, January 4 - 5, 2030."


@pytest.mark.parametrize(
    "timezone", ["America/Indianapolis", "America/Louisville", "Asia/Calcutta", "Europe/Kiev"]
)
async def test_a_tournament_can_be_in_a_timezone_browsers_give_its_old_name(
    client: httpx.AsyncClient, timezone: str
):
    host = await create_account("host")

    await publish(client, host, LISTED_TOURNAMENT | {"endDate": "2030-01-05", "timezone": timezone})

    page = json_object(await client.get(TOURNAMENT_PAGE))
    assert (page["end_date"], page["timezone"]) == ("2030-01-05", timezone)


async def test_a_listed_tournament_without_a_last_day_still_keeps_its_timezone(
    client: httpx.AsyncClient,
):
    host = await create_account("host")

    await publish(client, host, LISTED_TOURNAMENT | {"timezone": "Europe/London"})

    page = json_object(await client.get(TOURNAMENT_PAGE))
    assert (page["end_date"], page["timezone"]) == (None, "Europe/London")
    # Already the 5th there when it starts.
    assert page["seo_description"] == "3v3 Call of Duty tournament, January 5, 2030."


@pytest.mark.parametrize(
    ("last_day", "field", "message"),
    [
        (
            {"endDate": "2030-01-03", "timezone": "America/New_York"},
            "endDate",
            "The event can't end before the day it starts.",
        ),
        # The 4th in New York, but the 5th here.
        (
            {"endDate": "2030-01-04", "timezone": "Europe/London"},
            "endDate",
            "The event can't end before the day it starts.",
        ),
        ({"endDate": "2030-01-05"}, "timezone", "Pick the timezone the last day is in."),
    ],
    ids=["before it starts", "before it starts in its timezone", "no timezone"],
)
async def test_a_tournaments_last_day_has_to_fit(
    client: httpx.AsyncClient, last_day: dict[str, str], field: str, message: str
):
    assert_refused_for(await refusal(client, LISTED_TOURNAMENT | last_day), {field: message})


async def test_a_tournament_switched_away_and_back_publishes_what_was_saved(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    last_day = {"endDate": "2030-01-05", "timezone": "America/New_York"}
    draft_id = await ready_draft(client, host, LISTED_TOURNAMENT | last_day)

    for switch in (
        {"eventType": "lan"},
        {"hosting": "hosted"},
        {"eventType": "convention", "hosting": "listed"},
        {"eventType": "tournament"},
    ):
        json_object(await save(client, host, draft_id, **switch))
    json_object(await publish_draft(client, host, draft_id))

    page = json_object(await client.get(TOURNAMENT_PAGE))
    assert (page["end_date"], page["timezone"]) == ("2030-01-05", "America/New_York")
    assert (page["skills"], page["regions"], page["best_of"]) == (["Amateur"], ["NA", "EU"], 5)


async def test_listed_tournaments_are_only_for_call_of_duty(client: httpx.AsyncClient):
    refused = await refusal(client, LISTED_TOURNAMENT | {"game": "halo", "gameTitle": "halo_3"})

    assert_refused_for(refused, {"game": ONLY_CALL_OF_DUTY})


async def test_a_listed_tournament_can_be_for_every_skill_level(client: httpx.AsyncClient):
    host = await create_account("host")
    levels = ["Novice", "Amateur", "Expert", "Agent", "Master", "Challenger"]

    await publish(client, host, LISTED_TOURNAMENT | {"skills": levels})

    assert json_object(await client.get(TOURNAMENT_PAGE))["skills"] == levels


async def test_a_skill_level_saved_before_they_were_fixed_is_refused(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await ready_outdated_draft(host, LISTED_TOURNAMENT | {"skills": ["Amateur", "Pro"]})

    refused = await publish_draft(client, host, draft_id)

    assert_refused_for(
        refused, {"skills": "The saved skills isn't accepted any more. Enter it again."}
    )


async def test_a_tournament_listed_before_these_rules_reads_as_it_did(client: httpx.AsyncClient):
    host = await create_account("host")
    published = await publish(client, host, LISTED_TOURNAMENT)
    await make_older_tournament(published["id"], game="halo", skills=["8s", "Bronze"])

    page = json_object(await client.get(TOURNAMENT_PAGE))

    assert (page["game"], page["skills"], page["stage"]) == ("Halo", ["8s", "Bronze"], "upcoming")
    assert (page["end_date"], page["timezone"]) == (None, None)
