import uuid
from datetime import UTC, date, datetime
from typing import Any

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from app.core.db import AsyncSessionLocal
from app.models.games import Games
from app.models.host_data import Events, TournamentEvents

# What the database stores and refuses in `tournament_events`, whichever code or script writes it.

LISTED: dict[str, Any] = {"hosting": "listed", "external_url": "https://weekend.example.com"}
HOSTED: dict[str, Any] = {"hosting": "hosted", "external_url": None, "team_size": 4}
SETTINGS: dict[str, Any] = {
    "best_of": 3,
    "platform": "console_only",
    "regions": ["NA"],
    "skills": ["Novice", "Amateur"],
}


async def add_event(event_type: str, facts: dict[str, Any]) -> uuid.UUID:
    event_id = uuid.uuid4()
    async with AsyncSessionLocal.begin() as db:
        halo = (await db.scalars(select(Games.id).where(Games.key == "halo"))).one()
        db.add(
            Events(
                id=event_id,
                event_type=event_type,
                name="Weekend Cup",
                path="/weekend-cup",
                game_id=halo,
                starts_at=datetime(2026, 9, 4, 16, tzinfo=UTC),
                end_date=date(2026, 9, 6),
                timezone="America/New_York",
                **facts,
            )
        )
    return event_id


async def add_match_settings(event_id: uuid.UUID, **changes: Any) -> None:
    async with AsyncSessionLocal.begin() as db:
        db.add(TournamentEvents(event_id=event_id, **SETTINGS | changes))


async def tournaments_with_match_settings() -> list[uuid.UUID]:
    async with AsyncSessionLocal() as db:
        return list((await db.scalars(select(TournamentEvents.event_id))).all())


async def test_a_listed_tournament_has_match_settings():
    event_id = await add_event("tournament", LISTED)

    await add_match_settings(event_id)

    assert await tournaments_with_match_settings() == [event_id]


async def test_a_listed_tournament_is_for_one_or_more_skills():
    event_id = await add_event("tournament", LISTED)

    await add_match_settings(event_id, skills=["Novice", "Amateur"])

    async with AsyncSessionLocal() as db:
        assert (await db.get_one(TournamentEvents, event_id)).skills == ["Novice", "Amateur"]


@pytest.mark.parametrize("regions", [["USA"], ["NA", "EU"], ["ALL"]])
async def test_a_listed_tournament_is_open_to_one_or_more_regions(regions: list[str]):
    event_id = await add_event("tournament", LISTED)

    await add_match_settings(event_id, regions=regions)

    async with AsyncSessionLocal() as db:
        assert (await db.get_one(TournamentEvents, event_id)).regions == regions


@pytest.mark.parametrize(
    ("event_type", "facts"),
    [
        ("tournament", HOSTED),
        ("lan", LISTED),
        ("league", LISTED),
        ("lan", HOSTED),
    ],
    ids=["hosted tournament", "listed LAN", "listed league", "hosted LAN"],
)
async def test_other_events_cant_have_match_settings(event_type: str, facts: dict[str, Any]):
    event_id = await add_event(event_type, facts)

    with pytest.raises(IntegrityError, match="tournament_events_listed_tournament_fkey"):
        await add_match_settings(event_id)


@pytest.mark.parametrize(
    "change",
    [HOSTED, {"event_type": "lan"}, {"event_type": "WAGER", "hosting": None}],
    ids=["hosted", "a LAN", "a listed platform"],
)
async def test_a_tournament_with_match_settings_stays_a_listed_tournament(change: dict[str, Any]):
    event_id = await add_event("tournament", LISTED)
    await add_match_settings(event_id)

    with pytest.raises(IntegrityError, match="tournament_events_listed_tournament_fkey"):
        async with AsyncSessionLocal.begin() as db:
            await db.execute(update(Events).where(Events.id == event_id).values(change))


async def test_a_tournament_becomes_hosted_once_its_match_settings_are_deleted():
    event_id = await add_event("tournament", LISTED)
    await add_match_settings(event_id)

    async with AsyncSessionLocal.begin() as db:
        await db.execute(delete(TournamentEvents).where(TournamentEvents.event_id == event_id))
        await db.execute(update(Events).where(Events.id == event_id).values(HOSTED))

    async with AsyncSessionLocal() as db:
        assert (await db.get_one(Events, event_id)).hosting == "hosted"


async def test_deleting_a_tournament_deletes_its_match_settings():
    event_id = await add_event("tournament", LISTED)
    await add_match_settings(event_id)

    async with AsyncSessionLocal.begin() as db:
        await db.execute(delete(Events).where(Events.id == event_id))

    assert await tournaments_with_match_settings() == []


@pytest.mark.parametrize(
    ("changes", "rule"),
    [
        ({"best_of": 4}, "best_of"),
        ({"best_of": 11}, "best_of"),
        ({"platform": "pc"}, "platform"),
        ({"regions": []}, "regions"),
        ({"regions": ["Canada"]}, "regions"),
        ({"regions": ["NA", None]}, "regions"),
        ({"regions": ["ALL", "NA"]}, "regions"),
        ({"skills": []}, "skills"),
        ({"skills": ["Novice", ""]}, "skills"),
        ({"skills": ["Novice", None]}, "skills"),
    ],
)
async def test_impossible_match_settings_are_refused(changes: dict[str, Any], rule: str):
    event_id = await add_event("tournament", LISTED)

    with pytest.raises(IntegrityError, match=f"ck_tournament_events_{rule}"):
        await add_match_settings(event_id, **changes)
