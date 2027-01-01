import httpx
import pytest

from app.models.host_data import Events, EventType, Hosting
from app.services.event_page_paths import event_page_path, own_event_page_path
from tests.support.accounts import create_staff
from tests.support.hosted_events import create_event, event_page
from tests.support.listed_brackets import create_bracket
from tests.support.passes import add_tier, create_lan
from tests.support.responses import json_object

# Where events' pages are on the site. Written out on purpose: the frontend's tests of its own
# addresses have the same ones, and nothing else keeps the two in step.


def event(event_type: EventType, hosting: Hosting = "listed") -> Events:
    return Events(event_type=event_type, hosting=hosting, path="/friday-cup")


@pytest.mark.parametrize("hosting", ["listed", "hosted"])
@pytest.mark.parametrize(
    ("event_type", "path"),
    [("lan", "/lans/friday-cup"), ("tournament", "/tournaments/friday-cup")],
)
def test_a_lan_or_tournament_has_an_event_page_however_its_hosted(
    event_type: EventType, hosting: Hosting, path: str
):
    assert event_page_path(event(event_type, hosting)) == path


@pytest.mark.parametrize(
    ("game", "path"),
    [
        ("Call of Duty", "/games/call-of-duty/leagues/friday-cup"),
        ("Warzone", "/games/warzone/leagues/friday-cup"),
        ("Halo", "/games/halo/leagues/friday-cup"),
        ("CS2", "/games/CS2/leagues/friday-cup"),
        ("League of Legends", "/games/LoL/leagues/friday-cup"),
        ("Rocket League", "/games/RocketLeague/leagues/friday-cup"),
        ("Valorant", "/games/Valorant/leagues/friday-cup"),
    ],
)
def test_a_listed_leagues_event_page_is_under_its_game(game: str, path: str):
    assert event_page_path(event("league"), game=game) == path


def test_a_hosted_league_has_no_event_page():
    hosted_league = event("league", "hosted")

    assert event_page_path(hosted_league, game="Halo") is None
    with pytest.raises(ValueError, match="no Event Page"):
        own_event_page_path(hosted_league, game="Halo")


@pytest.mark.parametrize("game", [None, "Chess"])
def test_a_league_without_one_of_the_sites_games_is_refused(game: str | None):
    with pytest.raises(ValueError, match="no page on the site"):
        event_page_path(event("league"), game=game)


@pytest.mark.parametrize(
    ("event_type", "path"),
    [("lan", "/lans/friday-cup"), ("tournament", "/tournaments/friday-cup"), ("league", None)],
)
async def test_a_hosted_events_bracket_says_where_its_event_page_is(
    client: httpx.AsyncClient, event_type: str, path: str | None
):
    event = await create_event(name="Friday Cup", event_type=event_type)

    assert (await event_page(client, event))["eventPagePath"] == path


async def test_a_listed_lans_bracket_says_where_the_lans_event_page_is(client: httpx.AsyncClient):
    staff = await create_staff()
    lan = await create_lan(name="Friday Cup", path="/series/friday-cup")
    await add_tier(lan, requires_team=True, team_size=4)
    bracket = json_object(await create_bracket(client, staff, lan), 201)

    page = await event_page(client, bracket["public_id"])

    assert page["eventPagePath"] == "/lans/series/friday-cup"
