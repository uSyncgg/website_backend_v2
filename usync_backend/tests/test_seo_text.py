from datetime import UTC, date, datetime, time
from typing import Any

import httpx
import pytest

from tests.support.accounts import create_account
from tests.support.converting import listed_tournament
from tests.support.hosted_events import create_event, event_page, posted
from tests.support.information_pages import LAN_PAGE, TOURNAMENT_PAGE
from tests.support.listings import AUTUMN_LEAGUE_PAGE, autumn_league
from tests.support.passes import create_lan
from tests.support.responses import json_object

# The title and description search results and shared links show for an event.


async def seo_at(client: httpx.AsyncClient, url: str) -> tuple[str, str]:
    page = json_object(await client.get(url))
    return page["seo_title"], page["seo_description"]


async def friday_cup_lan(**fields: Any) -> None:
    """A listed Halo LAN at LAN_PAGE, in Columbus on January 1, 2030, unless told otherwise."""

    await create_lan(
        **{"name": "Friday Cup", "path": "/friday-cup", "location": "Columbus, OH"} | fields
    )


async def test_a_listed_lan_is_described_by_what_its_host_entered(client: httpx.AsyncClient):
    await friday_cup_lan(team_size=4, description="Bring a pad.\n\nDoors open at 9.")

    assert await seo_at(client, LAN_PAGE) == (
        "Friday Cup - Halo",
        "4v4 Halo LAN in Columbus, OH, January 1, 2030. Bring a pad. Doors open at 9.",
    )


async def test_a_convention_has_no_game_or_team_size(client: httpx.AsyncClient):
    await friday_cup_lan(game="Conventions")

    assert await seo_at(client, LAN_PAGE) == (
        "Friday Cup",
        "Convention in Columbus, OH, January 1, 2030.",
    )


async def test_a_listed_tournament_has_no_place(client: httpx.AsyncClient):
    host = await create_account("host")
    await listed_tournament(client, host, description="Bring a pad.")

    # It starts at 3 in the morning on the 5th in UTC.
    assert await seo_at(client, TOURNAMENT_PAGE) == (
        "Friday Cup - Rocket League",
        "3v3 Rocket League tournament, January 4, 2030. Bring a pad.",
    )


async def test_a_listed_league_can_have_no_start(client: httpx.AsyncClient):
    await autumn_league()

    assert await seo_at(client, AUTUMN_LEAGUE_PAGE) == ("Autumn League - Halo", "4v4 Halo league.")


@pytest.mark.parametrize(
    ("event_type", "url", "summary"),
    [
        ("lan", LAN_PAGE, "2v2 Call of Duty LAN in Toledo, OH, January 1, 2030."),
        ("tournament", TOURNAMENT_PAGE, "2v2 Call of Duty tournament, January 1, 2030."),
    ],
)
async def test_a_hosted_event_says_the_same_on_both_its_pages(
    client: httpx.AsyncClient, event_type: str, url: str, summary: str
):
    event = await create_event(
        name="Friday Cup",
        event_type=event_type,
        venue="Toledo, OH",
        starts_at=datetime(2030, 1, 1, 18, tzinfo=UTC),
    )

    bracket_page = await event_page(client, event)

    text = ("Friday Cup - Call of Duty", summary)
    assert await seo_at(client, url) == text
    assert (bracket_page["seoTitle"], bracket_page["seoDescription"]) == text


async def test_a_lans_text_has_the_dates_at_the_venue(client: httpx.AsyncClient):
    """It starts on September 4 in UTC."""

    await friday_cup_lan(
        first_day=date(2030, 9, 3),
        last_day=date(2030, 9, 6),
        start_time=time(20),
        timezone="Pacific/Honolulu",
    )

    _, description = await seo_at(client, LAN_PAGE)

    assert description == "Halo LAN in Columbus, OH, September 3 - 6, 2030."


@pytest.mark.parametrize("location", ["", " ,", "Columbus,\n OH, "])
async def test_an_untidy_or_missing_place_leaves_no_stray_punctuation(
    client: httpx.AsyncClient, location: str
):
    await friday_cup_lan(location=location, description=" \n ")

    _, description = await seo_at(client, LAN_PAGE)

    place = " in Columbus, OH" if "Columbus" in location else ""
    assert description == f"Halo LAN{place}, January 1, 2030."


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        (
            {"seo_title": "Friday Cup | uSync"},
            ("Friday Cup | uSync", "Halo LAN in Columbus, OH, January 1, 2030."),
        ),
        (
            {"seo_description": "Ohio's biggest LAN."},
            ("Friday Cup - Halo", "Ohio's biggest LAN."),
        ),
    ],
    ids=["title", "description"],
)
async def test_text_usync_wrote_is_kept_field_by_field(
    client: httpx.AsyncClient, stored: dict[str, str], shown: tuple[str, str]
):
    await friday_cup_lan(**stored)

    assert await seo_at(client, LAN_PAGE) == shown


async def test_the_text_follows_the_hosts_edits(client: httpx.AsyncClient):
    host = await create_account("host")
    public_id = await posted(client, host, description="Bring a pad.")
    before = await seo_at(client, TOURNAMENT_PAGE)

    edited = await client.patch(
        f"/brackets/{public_id}",
        json={"name": "Saturday Cup", "description": "Pads provided."},
        headers=host.headers,
    )
    json_object(edited)
    delayed = await client.post(
        f"/brackets/{public_id}/delays",
        json={"startsAt": "2030-01-02T18:00:00Z", "reason": ""},
        headers=host.headers,
    )
    json_object(delayed)

    assert before == (
        "Friday Cup - Rocket League",
        "4v4 Rocket League tournament, January 1, 2030. Bring a pad.",
    )
    assert await seo_at(client, TOURNAMENT_PAGE) == (
        "Saturday Cup - Rocket League",
        "4v4 Rocket League tournament, January 2, 2030. Pads provided.",
    )


@pytest.mark.parametrize(
    ("description", "shown"),
    [
        (
            f"Doors open at 9.\r\n\r\nBring a pad{', a pad' * 20}",
            f" Doors open at 9. Bring a pad{', a pad' * 11}, a…",
        ),
        ("https://example.com/" + "a" * 200, ""),
    ],
    ids=["at a word", "with no word that fits"],
)
async def test_a_long_description_is_cut(client: httpx.AsyncClient, description: str, shown: str):
    await friday_cup_lan(description=description)

    _, text = await seo_at(client, LAN_PAGE)

    assert text == f"Halo LAN in Columbus, OH, January 1, 2030.{shown}"
    assert len(text) <= 155
