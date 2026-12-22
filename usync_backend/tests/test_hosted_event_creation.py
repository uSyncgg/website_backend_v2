from typing import Any

import httpx
import pytest

from app.core import clock
from app.services import brackets
from tests.support.accounts import add_profile, create_account
from tests.support.hosted_events import event_page, post_event, posted
from tests.support.listings import create_league_parent
from tests.support.passes import create_lan
from tests.support.responses import assert_refused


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

    assert_refused(refused, 422, detail)


async def test_an_event_cant_be_posted_from_a_player_profile(client: httpx.AsyncClient):
    player = await create_account("player")

    refused = await post_event(client, player)

    assert_refused(refused, 403, "Post events from a host profile.")


async def test_an_account_can_only_have_so_many_published_events(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(brackets, "MAX_EVENTS_PER_HOST", 3)
    host = await create_account("host")
    venue = await add_profile(host, "venue")
    await create_lan(owner=host, host=venue)
    await create_lan(owner=host)
    await posted(client, host)

    refused = await post_event(client, host)

    assert_refused(refused, 409, "An account can have up to 3 published events.")
    await posted(client, await create_account("host"))


async def test_cancelled_events_and_league_parents_dont_count_toward_the_event_limit(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(brackets, "MAX_EVENTS_PER_HOST", 1)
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
        client, host, game="halo", gameTitle="halo_combat_evolved", teamSize="2v2"
    )

    page = await event_page(client, public_id)
    assert (page["game"], page["gameTitle"], page["teamSize"]) == (
        "Halo",
        "Halo: Combat Evolved",
        "2v2",
    )
