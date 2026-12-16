import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.db import AsyncSessionLocal
from app.models.games import Games
from app.models.host_data import Events

# What the database refuses to store in `events`, whichever code or script writes it.

HOSTED: dict[str, Any] = {
    "hosting": "hosted",
    "name": "Friday Cup",
    "path": "/friday-cup",
    "starts_at": "2026-09-04 22:00Z",
    "team_size": 4,
}
LISTED_LAN: dict[str, Any] = {
    "event_type": "lan",
    "hosting": "listed",
    "name": "Frag Fest",
    "path": "/frag-fest",
    "external_url": "https://fragfest.example.com",
    "starts_at": "2026-09-04 16:00Z",
    "end_date": "2026-09-06",
    "timezone": "America/New_York",
}
LISTED_LEAGUE: dict[str, Any] = {
    "event_type": "league",
    "hosting": "listed",
    "name": "Ladder League",
    "path": "/ladder-league",
    "external_url": "https://ladder.example.com",
}
TOURNAMENT = HOSTED | {"event_type": "tournament"}


async def save(facts: dict[str, Any], game: str | None = "halo") -> None:
    async with AsyncSessionLocal.begin() as db:
        game_id = await db.scalar(select(Games.id).where(Games.key == game))
        # Text for the dates, so Postgres reads them as it would in a script.
        columns = {"id": uuid.uuid4(), "game_id": game_id} | facts
        names = ", ".join(columns)
        values = ", ".join(
            "NULL" if value is None else "'" + str(value).replace("'", "''") + "'"
            for value in columns.values()
        )
        connection = await db.connection()
        await connection.exec_driver_sql(f"INSERT INTO events ({names}) VALUES ({values})")


@pytest.mark.parametrize(
    ("facts", "game"),
    [
        (LISTED_LAN, "halo"),
        (LISTED_LAN, None),
        (HOSTED | {"event_type": "lan"}, "halo"),
        (LISTED_LEAGUE, "halo"),
        (HOSTED | {"event_type": "league"}, "halo"),
        (TOURNAMENT, "halo"),
        (LISTED_LAN | {"event_type": "tournament"}, "halo"),
        ({"event_type": "WAGER"}, None),
        ({"event_type": "XP"}, None),
        ({"event_type": "league_parent"}, None),
        (LISTED_LAN | {"prize_cents": 50000, "prize_basis": "guaranteed"}, "halo"),
        (LISTED_LAN | {"cancelled_at": "2026-09-01"}, "halo"),
        (TOURNAMENT | {"cancelled_at": "2026-09-01", "cancel_reason": "host"}, "halo"),
    ],
    ids=[
        "listed LAN",
        "convention",
        "hosted LAN with only a start",
        "listed league with no dates",
        "hosted league",
        "hosted tournament",
        "listed tournament",
        "listed platform",
        "head-to-head listing",
        "league parent",
        "guaranteed prize",
        "cancelled listing",
        "cancelled hosted event",
    ],
)
async def test_a_real_event_is_stored(facts: dict[str, Any], game: str | None):
    await save(facts, game)

    async with AsyncSessionLocal() as db:
        assert len((await db.scalars(select(Events.id))).all()) == 1


@pytest.mark.parametrize(
    ("facts", "game", "rule"),
    [
        (LISTED_LAN | {"hosting": None}, "halo", "hosting"),
        # Several rules refuse this one.
        (LISTED_LAN | {"hosting": "unsure"}, "halo", ""),
        (LISTED_LAN | {"event_type": "WAGER"}, "halo", "hosting"),
        (LISTED_LAN | {"event_type": "league_parent"}, "halo", "hosting"),
        ({"event_type": "LEAGUE"}, None, "event_type"),
        ({"event_type": "raffle"}, None, "event_type"),
        (LISTED_LAN | {"name": " "}, "halo", "name"),
        (LISTED_LAN | {"path": None}, "halo", "path"),
        (LISTED_LAN | {"path": "frag-fest"}, "halo", "path"),
        (LISTED_LAN | {"path": "/all"}, "halo", "path"),
        (TOURNAMENT | {"path": "/call-of-duty-tournaments"}, "halo", "path"),
        (LISTED_LEAGUE, None, "game"),
        (TOURNAMENT, None, "game"),
        (HOSTED | {"event_type": "lan"}, None, "game"),
        (LISTED_LAN | {"external_url": None}, "halo", "external_url"),
        (LISTED_LAN | {"external_url": ""}, "halo", "external_url"),
        (TOURNAMENT | {"external_url": "https://example.com"}, "halo", "external_url"),
        (LISTED_LAN | {"starts_at": None}, "halo", "dates"),
        (LISTED_LAN | {"end_date": None}, "halo", "dates"),
        (LISTED_LAN | {"timezone": None}, "halo", "dates"),
        (TOURNAMENT | {"starts_at": None}, "halo", "dates"),
        # 10 PM on the 3rd in New York is already the 4th in UTC.
        (
            LISTED_LAN | {"starts_at": "2026-09-05 02:00Z", "end_date": "2026-09-03"},
            "halo",
            "end_date",
        ),
        (TOURNAMENT | {"end_date": "2026-09-06"}, "halo", "end_date"),
        (TOURNAMENT | {"team_size": None}, "halo", "team_size"),
        (LISTED_LAN | {"team_size": 11}, "halo", "team_size"),
        (LISTED_LAN | {"cancel_reason": "host"}, "halo", "cancelled"),
        (TOURNAMENT | {"cancelled_at": "2026-09-01"}, "halo", "cancelled"),
        (LISTED_LAN | {"prize_cents": 50000}, "halo", "listed_money"),
        (LISTED_LAN | {"prize_basis": "guaranteed"}, "halo", "listed_money"),
        (TOURNAMENT | {"entry_fee_cents": 500}, "halo", "listed_money"),
        (TOURNAMENT | {"fee_details": "{$5}"}, "halo", "listed_money"),
    ],
)
async def test_an_impossible_event_is_refused(facts: dict[str, Any], game: str | None, rule: str):
    with pytest.raises(IntegrityError, match=f"ck_events_{rule}"):
        await save(facts, game)


async def test_an_end_date_on_the_first_day_at_the_venue_is_allowed():
    # Already the 5th in UTC.
    await save(LISTED_LAN | {"starts_at": "2026-09-05 02:00Z", "end_date": "2026-09-04"})


async def test_paths_are_unique_across_lans():
    await save(LISTED_LAN)

    with pytest.raises(IntegrityError, match="uq_events_lan_path"):
        await save(HOSTED | {"event_type": "lan", "path": "/frag-fest"}, "valorant")


async def test_paths_are_unique_across_tournaments():
    await save(TOURNAMENT)

    with pytest.raises(IntegrityError, match="uq_events_tournament_path"):
        await save(TOURNAMENT, "valorant")


async def test_league_paths_are_unique_per_game():
    await save(LISTED_LEAGUE)
    await save(LISTED_LEAGUE, "valorant")

    with pytest.raises(IntegrityError, match="uq_events_league_game_path"):
        await save(LISTED_LEAGUE)


async def test_different_kinds_of_event_can_share_a_path():
    await save(LISTED_LAN | {"path": "/friday-cup"})
    await save(LISTED_LEAGUE | {"path": "/friday-cup"})
    await save(TOURNAMENT)
