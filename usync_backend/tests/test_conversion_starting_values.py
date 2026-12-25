import uuid

import httpx
import pytest

from tests.support.accounts import Account, add_player_profile, create_account, create_staff
from tests.support.converting import (
    TOURNAMENT_PAGE,
    convert,
    listed_tournament,
    starting_values,
)
from tests.support.event_drafts import LISTED_LAN
from tests.support.hosted_events import event_page
from tests.support.listed_brackets import create_bracket
from tests.support.listings import create_league
from tests.support.passes import add_tier, create_lan
from tests.support.responses import assert_refused, json_object

# What the Convert to Hosted form starts with, from the listing. Who may see it, and in which
# stages, is in test_event_permissions.py and test_event_stages.py.

# Shown for reference: the form has its own prize settings.
ADVERTISED_PRIZE = ("prizeCents", "prizeBasis")


async def test_the_form_starts_with_what_a_listed_tournament_says(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await listed_tournament(
        client,
        host,
        game="call_of_duty",
        gameTitle="black_ops_7",
        gameMode="hardpoint",
        teamSize="4v4",
        bestOf=7,
        platform="console_only",
    )
    listed = json_object(await client.get(TOURNAMENT_PAGE))

    values = json_object(await starting_values(client, event_id, host))

    assert values == {
        "hostProfile": host.profile_public_id,
        "entryFeeCents": 0,
        "teamSize": "4v4",
        "gameTitle": "black_ops_7",
        "gameMode": "hardpoint",
        "bestOf": 7,
        "platform": "console_only",
        "prizeCents": None,
        "prizeBasis": None,
    }
    assert json_object(await client.get(TOURNAMENT_PAGE)) == listed


async def test_a_claimed_lan_starts_with_nothing_its_listing_doesnt_say(client: httpx.AsyncClient):
    owner = await create_account("host")
    lan = await create_lan(owner=owner, fee_details=["$100 per team"])

    values = json_object(await starting_values(client, lan.event_id, owner))

    assert values == dict.fromkeys(
        (
            "hostProfile",
            "entryFeeCents",
            "teamSize",
            "gameTitle",
            "gameMode",
            "bestOf",
            "platform",
            "prizeCents",
            "prizeBasis",
        )
    )


async def test_a_lan_its_host_posted_starts_with_its_fee_team_size_and_prize(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    # More than a hosted event may charge, which the host changes on the form.
    listed = LISTED_LAN | {
        "entryFeeCents": 60_000,
        "prizeCents": 100_000,
        "prizeBasis": "entrant_based",
    }
    event_id = await listed_tournament(client, host, **listed)

    values = json_object(await starting_values(client, event_id, host))

    assert values == {
        "hostProfile": host.profile_public_id,
        "entryFeeCents": 60_000,
        "teamSize": "4v4",
        "gameTitle": None,
        "gameMode": None,
        "bestOf": None,
        "platform": None,
        "prizeCents": 100_000,
        "prizeBasis": "entrant_based",
    }


@pytest.mark.parametrize("whose", ["another host's", "the owner's player profile"])
async def test_a_host_profile_that_isnt_one_of_the_owners_is_left_out(
    client: httpx.AsyncClient, whose: str
):
    owner = await create_account("host")
    shown = (
        await create_account("host")
        if whose == "another host's"
        else await add_player_profile(owner)
    )
    lan = await create_lan(owner=owner, host=shown)

    values = json_object(await starting_values(client, lan.event_id, owner))

    assert values["hostProfile"] is None


async def test_the_form_converts_with_the_values_it_started_with(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await listed_tournament(client, host, entryFeeCents=500, platform="console_only")
    values = json_object(await starting_values(client, event_id, host))
    form = {name: value for name, value in values.items() if name not in ADVERTISED_PRIZE}
    filled_in = {
        "format": "single_elim",
        "prizeFunding": "entry_funded",
        "payoutStructure": [10_000],
    }

    converted = await convert(client, event_id, host, form | filled_in)

    page = await event_page(client, json_object(converted)["bracketPublicId"], host)
    assert {name: page[name] for name in ("hostProfile", "teamSize", "bestOf", "platform")} == {
        "hostProfile": host.profile_public_id,
        "teamSize": "3v3",
        "bestOf": 5,
        "platform": "console_only",
    }
    assert json_object(await client.get(TOURNAMENT_PAGE))["entry_fee_cents"] == 500


@pytest.mark.parametrize("why", ["convention", "league", "passes", "staff-built bracket"])
async def test_an_event_that_cant_convert_says_so_as_converting_does(
    client: httpx.AsyncClient, why: str
):
    owner = await create_account("host")
    event_id = await unconvertible_event(client, owner, why)

    refused = await starting_values(client, event_id, owner)

    assert_refused(
        refused, 409, json_object(await convert(client, event_id, owner, {}), 409)["detail"]
    )


async def unconvertible_event(client: httpx.AsyncClient, owner: Account, why: str) -> uuid.UUID:
    if why == "league":
        return await create_league(
            owner=owner,
            name="Autumn League",
            path="/autumn-league",
            game="Halo",
            url="https://example.com",
            team_size="4v4",
            seasonality="Fall",
            region="NA",
        )
    lan = await create_lan(owner=owner, game="Conventions" if why == "convention" else "Halo")
    if why in ("passes", "staff-built bracket"):
        await add_tier(lan, requires_team=True, team_size=2)
    if why == "staff-built bracket":
        staff = await create_staff(can_manage_money=False)
        json_object(await create_bracket(client, staff, lan), 201)
    return lan.event_id
