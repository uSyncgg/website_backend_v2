from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.support.accounts import Account, create_account, create_staff
from tests.support.converting import conversion_form, convert, listed_tournament
from tests.support.hosted_events import posted
from tests.support.listings import create_league
from tests.support.passes import create_lan
from tests.support.responses import json_list, json_object
from tests.support.staff_listings import STAFF_TOURNAMENT, post_listing
from tests.support.tournaments import make_older_tournament
from tests.support.whole_events import DAY, cancel, start_in

# The listed tournaments on a game's tournaments page.


async def on_page(client: httpx.AsyncClient, game: str = "Call of Duty") -> list[dict[str, Any]]:
    return json_list(await client.get(f"/events/listed/tournaments/{game}"))


async def names_on_page(client: httpx.AsyncClient, game: str = "Call of Duty") -> list[str]:
    return [tournament["name"] for tournament in await on_page(client, game)]


async def tournament_starting(
    client: httpx.AsyncClient, host: Account, wait: timedelta, **fields: Any
) -> str:
    event_id = await listed_tournament(client, host, **fields)
    await start_in(event_id, wait)
    return event_id


async def test_a_games_page_shows_what_a_listed_tournament_is_and_costs(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await listed_tournament(
        client, host, entryFeeCents=2_500, prizeCents=50_000, prizeBasis="guaranteed"
    )

    [tournament] = await on_page(client)

    starts_at = datetime.fromisoformat(tournament.pop("starts_at"))
    assert starts_at == datetime.fromisoformat("2030-01-05T03:00:00Z")
    assert tournament == {
        "event_id": event_id,
        "name": "Friday Cup",
        "path": "/friday-cup",
        "hosting": "listed",
        "bracket_public_id": None,
        "stage": "upcoming",
        "team_size": "3v3",
        "staff_fee_details": [],
        "entry_fee_cents": 2_500,
        "entry_fee_text": None,
        "prize_cents": 50_000,
        "prize_basis": "guaranteed",
        "prize_text": None,
    }


async def test_a_games_page_shows_what_staff_wrote_of_a_tournaments_cost(
    client: httpx.AsyncClient,
):
    form = STAFF_TOURNAMENT | {"feeDetails": ["$10 at the door"]}
    json_object(await post_listing(client, await create_staff(), form), 201)

    [tournament] = await on_page(client)

    assert tournament["staff_fee_details"] == ["$10 at the door"]


async def test_a_games_page_has_its_current_listed_tournaments_soonest_first(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    lasting = {"endDate": "2030-01-06", "timezone": "America/New_York"}
    await tournament_starting(client, host, 9 * DAY, name="Later")
    await tournament_starting(client, host, DAY, name="Soon")
    await tournament_starting(client, host, -DAY, name="Underway", **lasting)
    await tournament_starting(client, host, -2 * DAY, name="Completed")
    called_off = await tournament_starting(client, host, 2 * DAY, name="Cancelled")
    json_object(await cancel(client, called_off, host))

    shown = await on_page(client)

    assert [(tournament["name"], tournament["stage"]) for tournament in shown] == [
        ("Underway", "underway"),
        ("Soon", "upcoming"),
        ("Later", "upcoming"),
    ]


async def test_a_games_page_leaves_out_other_kinds_of_events(client: httpx.AsyncClient):
    host = await create_account("host")
    await listed_tournament(client, host, name="Listed")
    await posted(client, host, name="Hosted")
    converted = await listed_tournament(client, host, name="Converted")
    form = conversion_form(host, name="Converted")
    json_object(await convert(client, converted, host, form))
    await create_lan(name="LAN", game="Call of Duty")
    await create_league(name="League", path="/league", game="Call of Duty")

    assert await names_on_page(client) == ["Listed"]


async def test_a_games_page_leaves_out_other_games_tournaments(client: httpx.AsyncClient):
    host = await create_account("host")
    await listed_tournament(client, host, name="Cup")
    halo = await listed_tournament(client, host, name="Halo Cup")
    await make_older_tournament(halo, game="halo", skills=["Bronze"])

    assert await names_on_page(client) == ["Cup"]
    assert await names_on_page(client, "Halo") == ["Halo Cup"]


@pytest.mark.parametrize("game", ["Warzone", "No Such Game"])
async def test_a_game_with_no_listed_tournaments_has_an_empty_list(
    client: httpx.AsyncClient, game: str
):
    await listed_tournament(client, await create_account("host"))

    assert await on_page(client, game) == []
