import uuid
from collections.abc import Iterator

import httpx
import psycopg2.errors
import pytest

from tests.support.migration_events import STARTS_AT, game_id
from tests.support.migrations import MigrationDatabase, Row, database_at
from tests.support.responses import json_list, json_object

# The migration that turns old season text into the seasons a league runs in.

BEFORE = "c3e8b5d2a917"
AFTER = "d7f1a4c86e35"

# Text that names seasons exactly as the site words them, from db-tools' leagues.
MAPPED = {
    "Annual Spring Season": ["spring"],
    "Annual Summer Season": ["summer"],
    "Annual Fall Season": ["fall"],
    "Annual Winter Season": ["winter"],
    "Annual Spring and Fall Seasons": ["spring", "fall"],
    "Annual Spring, Summer, and Winter Seasons": ["spring", "summer", "winter"],
    "Annual Summer, Fall, and Winter Seasons": ["summer", "fall", "winter"],
    "Annual Spring, Summer, Fall, and Winter Seasons": ["spring", "summer", "fall", "winter"],
}
# Wording that only comes close to naming seasons, or that the site would show differently.
KEPT = [
    "Multiple Seasons Annually",
    "Annual Season",
    "Annual Early Spring Season",
    "Annual Spring and Fall Seasons (Estimated)",
    "Annual Fall - Spring Seasons",
    "Annual Fall and Spring Seasons",
    "Annual Winter and Spring Season",
    "Annual Spring, Summer, and Winter Leagues",
    "Annual April, August, and December Seasons",
    "annual spring season",
    "Fall",
    "",
]


@pytest.fixture
def database() -> Iterator[MigrationDatabase]:
    with database_at(BEFORE) as database:
        yield database


def add_league(database: MigrationDatabase, name: str, **own_fields: object) -> uuid.UUID:
    event_id = uuid.uuid4()
    database.insert(
        "events",
        id=event_id,
        event_type="league",
        hosting="listed",
        name=name,
        path=f"/{name}",
        game_id=game_id(database),
        external_url="https://ladder.example.com",
    )
    database.insert("league_events", event_id=event_id, region="NA", **own_fields)
    return event_id


def season_facts(database: MigrationDatabase) -> dict[uuid.UUID, Row]:
    rows = database.rows("SELECT event_id, seasons, seasonality FROM public.league_events")
    return {row.pop("event_id"): row for row in rows}


async def test_leagues_get_seasons_only_from_text_that_names_them_exactly(
    client: httpx.AsyncClient, database: MigrationDatabase
):
    texts = [*MAPPED, *KEPT]
    leagues = {
        text: add_league(database, f"league-{number}", seasonality=text)
        for number, text in enumerate(texts)
    }
    before = database.snapshot()

    printed = database.upgrade(AFTER)

    facts = season_facts(database)
    assert {text: facts[leagues[text]] for text in texts} == {
        text: {"seasons": seasons, "seasonality": None} for text, seasons in MAPPED.items()
    } | {text: {"seasons": [], "seasonality": text} for text in KEPT}
    assert f"{len(MAPPED)} of {len(texts)} leagues" in printed
    listed = [line for line in printed.splitlines() if "league-" in line]
    assert len(listed) == len(KEPT)
    for text in KEPT:
        [line] = [line for line in listed if str(leagues[text]) in line]
        assert repr(text) in line

    # The app reads the newest schema.
    database.upgrade("head")
    shown = json_list(await client.get("/events/leagues/Halo"))
    assert {league["event_id"]: league["seasonality"] for league in shown} == {
        str(event_id): text for text, event_id in leagues.items()
    }
    for number, text in enumerate(texts):
        page = json_object(await client.get(f"/events/leagues/Halo/league-{number}/information"))
        assert (page["seasonality"], page["stage"]) == (text, "upcoming")

    database.downgrade(BEFORE)
    assert database.snapshot() == before


def test_the_downgrade_gives_leagues_added_since_a_season_text(database: MigrationDatabase):
    database.upgrade(AFTER)
    seasonal = add_league(database, "seasonal", seasons=["fall", "spring"])
    once = add_league(database, "once")
    database.execute("UPDATE public.events SET starts_at = %s WHERE id = %s", [STARTS_AT, once])

    database.downgrade(BEFORE)

    rows = database.rows("SELECT event_id, seasonality FROM public.league_events")
    assert {row["event_id"]: row["seasonality"] for row in rows} == {
        seasonal: "Annual Spring and Fall Seasons",
        once: "October 30, 2026",
    }


@pytest.mark.parametrize(
    "own_fields",
    [
        {"seasons": ["autumn"]},
        {"seasons": ["fall", None]},
        {"seasons": ["fall"], "seasonality": "Annual Fall Season"},
    ],
    ids=["unknown season", "empty season", "seasons and old text"],
)
def test_the_database_refuses_seasons_that_make_no_sense(
    database: MigrationDatabase, own_fields: dict[str, object]
):
    database.upgrade(AFTER)

    with pytest.raises(psycopg2.errors.CheckViolation):
        add_league(database, "wrong", **own_fields)
