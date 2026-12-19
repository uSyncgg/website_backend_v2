from typing import Any

import httpx
import pytest

from tests.support.accounts import create_account
from tests.support.hosted_events import event_page, post_event, posted


@pytest.mark.parametrize(
    ("settings", "detail"),
    [
        ({"game": "halo"}, "Pick which Halo game."),
        ({"game": "halo", "gameTitle": "black_ops_7"}, "Pick which Halo game."),
        ({"gameMode": "hardpoint"}, "Rocket League doesn't have modes to pick from yet."),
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

    refused = await post_event(client, host, **settings)

    assert (refused.status_code, refused.json()["detail"]) == (422, detail)


async def test_an_event_cant_be_posted_from_a_player_profile(client: httpx.AsyncClient):
    player = await create_account("player")

    refused = await post_event(client, player)

    assert (refused.status_code, refused.json()["detail"]) == (
        403,
        "Post events from a host or venue profile.",
    )


async def test_a_created_event_shows_its_game_game_title_and_team_size_by_name(
    client: httpx.AsyncClient,
):
    host = await create_account("host")

    public_id = await posted(
        client, host, game="halo", gameTitle="halo_combat_evolved", teamSize="2v2"
    )

    page = await event_page(client, public_id)
    assert (page["game"], page["gameTitle"], page["teamSize"]) == (
        "Halo",
        "Halo: Combat Evolved",
        "2v2",
    )
