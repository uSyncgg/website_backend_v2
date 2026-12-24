import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import update

from app.core.db import AsyncSessionLocal
from app.models.host_data import Events, LeagueEvents
from tests.support.accounts import Account, create_account, create_staff
from tests.support.hosted_events import create_event, posted
from tests.support.listed_brackets import create_bracket
from tests.support.listings import create_league
from tests.support.migration_events import add_bracket_event
from tests.support.migrations import MigrationDatabase, Row, database_at
from tests.support.old_listings import OLD_LAN, OLD_LEAGUE, OLD_PARENT, OLD_PLATFORM
from tests.support.passes import Lan, add_tier, create_lan

# Every migration of home repo spec #168 together, up and all the way back down, with the app
# creating and changing events in between. Each migration's own test covers its details.

BEFORE = "b81c4e2f9d63"
DATES_FILE = "d41f6b8c2e07_lan_dates.csv"

STARTS_AT = datetime(2026, 10, 30, 14, 30, tzinfo=UTC)
CANCELLED_AT = datetime(2026, 9, 5, 12, tzinfo=UTC)

# A bracket_events row's facts that moved to `events`, or for a LAN's venue, to lan_events.
MOVED = (
    "name",
    "event_type",
    "host_profile_id",
    "game_id",
    "team_size",
    "starts_at",
    "description",
    "venue",
    "cancelled_at",
    "cancel_reason",
    "listed_lan_id",
)


def add_old_listing(
    database: MigrationDatabase, table: str, event_type: str, listing: dict[str, Any]
) -> uuid.UUID:
    event_id = uuid.uuid4()
    database.insert("events", id=event_id, event_type=event_type)
    id_column = "id" if table == "league_parent_events" else "event_id"
    database.insert(table, **{id_column: event_id} | listing)
    return event_id


def only(database: MigrationDatabase, table: str, id_column: str, value: object) -> Row:
    [row] = database.rows(f"SELECT * FROM public.{table} WHERE {id_column} = %s", [value])
    return row


async def requested(
    client: httpx.AsyncClient, account: Account, method: str, url: str, body: Any = None
) -> httpx.Response:
    response = await client.request(method, url, json=body, headers=account.headers)
    assert response.is_success, response.text
    return response


async def test_everything_goes_back_after_the_app_created_and_changed_events(
    client: httpx.AsyncClient,
):
    host, staff = await create_account("host"), await create_staff()
    with database_at(BEFORE) as database:
        # Listings from before. The first of each stays as it is. A LAN's date text can't come
        # back once dropped, so it's in the wording the downgrade writes.
        lan, renamed_lan, built_lan = (
            add_old_listing(
                database,
                "lan_events",
                "LAN",
                OLD_LAN | {"name": name, "path": path, "date": "October 30 - November 1, 2026"},
            )
            for name, path in (("Kept", "/kept"), ("Frag", "/frag"), ("Built", "/built"))
        )
        dates = "2026-10-30,2026-11-01,America/New_York,"
        database.replace_data_file(
            DATES_FILE,
            "event_id,name,start_date,end_date,timezone,cancelled\n"
            + "".join(f"{lan_id},LAN,{dates}\n" for lan_id in (lan, renamed_lan, built_lan)),
        )
        add_old_listing(database, "league_parent_events", "LEAGUE", OLD_PARENT)
        league, renamed_league, range_league = (
            add_old_listing(
                database, "league_events", "LEAGUE", OLD_LEAGUE | {"path": path, "team_size": size}
            )
            for path, size in (("/kept", "5v5"), ("/ladder", "5v5"), ("/range", "2v2 / 3v3"))
        )
        for table, event_type in (("wager_events", "WAGER"), ("xp_events", "XP")):
            add_old_listing(database, table, event_type, OLD_PLATFORM)

        # Hosted events and a staff-built bracket from before.
        hosted: dict[str, Any] = {
            "host_profile_id": host.profile_id,
            "venue": "Columbus, OH",
            "starts_at": STARTS_AT,
        }
        for event_type in ("lan", "league", "tournament"):
            add_bracket_event(database, f"evt-kept-{event_type}", event_type=event_type, **hosted)
        add_bracket_event(
            database,
            "evt-was-cancelled",
            cancelled_at=CANCELLED_AT,
            cancel_reason="admin",
            **hosted,
        )
        add_bracket_event(database, "evt-edited", event_type="lan", **hosted)
        add_bracket_event(database, "evt-deleted", **hosted)
        add_bracket_event(
            database,
            "evt-staff-built",
            **hosted
            | {"name": "Built", "event_type": "lan", "description": "", "listed_lan_id": built_lan},
        )
        before = database.snapshot()

        # The app's models need the newest schema, whichever that is.
        database.upgrade("head")

        # Hosted events created, edited, delayed, cancelled and deleted.
        new = {
            event_type: await posted(
                client,
                host,
                name="New Cup",
                eventType=event_type,
                teamSize="3v3",
                description="New.",
                venue="Toledo, OH",
            )
            for event_type in ("lan", "tournament")
        }
        # Can't be posted for now, so it's stored, with a host of its own.
        league_event = await create_event(
            name="New Cup",
            event_type="league",
            team_size=3,
            starts_at=datetime(2030, 1, 1, 18, tzinfo=UTC),
            description="New.",
        )
        edits = {"name": "Edited Cup", "description": "Edited.", "venue": "Dayton, OH"}
        await requested(client, host, "PATCH", "/brackets/evt-edited", edits)
        delay = {"startsAt": "2030-01-03T18:00:00Z"}
        await requested(client, host, "POST", "/brackets/evt-edited/delays", delay)
        await requested(client, host, "POST", f"/brackets/{new['tournament']}/cancel")
        await requested(client, host, "POST", "/brackets/evt-deleted/cancel")
        await requested(client, host, "DELETE", "/brackets/evt-deleted")

        # Changed listings, and new ones that take their old paths.
        async with AsyncSessionLocal.begin() as db:
            for event_id, path in ((renamed_lan, "/frag-2"), (renamed_league, "/ladder-2")):
                await db.execute(
                    update(Events)
                    .where(Events.id == event_id)
                    .values(name="Renamed", path=path, verified=False)
                )
            await db.execute(
                update(Events).where(Events.id == renamed_league).values(team_size=None)
            )
            await db.execute(
                update(LeagueEvents)
                .where(LeagueEvents.event_id == renamed_league)
                .values(team_size="Trios")
            )
        new_lan = await create_lan(name="New LAN", path="/frag", host=host, archived=True)
        new_league = await create_league(
            name="New League",
            game="Halo",
            path="/ladder",
            url="https://new.example.com",
            team_size="4v4",
            seasonality="2027",
            region="EU",
        )

        # A staff-built bracket on a listed LAN from before and on a new one. The second is
        # cancelled, which leaves its LAN listed.
        built = {}
        for lan_id, starts_at in (
            (renamed_lan, "2026-10-31T15:00:00Z"),
            (new_lan.event_id, "2030-01-01T18:00:00Z"),
        ):
            listed = Lan(event_id=lan_id, slug="")
            await add_tier(listed, requires_team=True, team_size=2)
            created = await create_bracket(client, staff, listed, starts_at=starts_at)
            assert created.status_code == 201, created.text
            built[lan_id] = created.json()["public_id"]
        await requested(client, host, "POST", f"/brackets/{built[new_lan.event_id]}/cancel")
        games = {row["name"]: row["id"] for row in database.rows("SELECT id, name FROM games")}

        database.downgrade(BEFORE)

        after = database.snapshot()
        for table in ("league_parent_events", "wager_events", "xp_events", "alembic_version"):
            assert after[table] == before[table]
        # A LAN, league or hosted event nobody changed is exactly as it was.
        for table, id_column, ids in (
            ("lan_events", "event_id", {lan, built_lan}),
            ("league_events", "event_id", {league, range_league}),
            (
                "bracket_events",
                "public_id",
                {
                    "evt-kept-lan",
                    "evt-kept-league",
                    "evt-kept-tournament",
                    "evt-was-cancelled",
                    "evt-staff-built",
                },
            ),
        ):
            names = {str(value) for value in ids}
            unchanged = [row for row in before[table] if row[id_column] in names]
            assert len(unchanged) == len(ids)
            assert [row for row in after[table] if row[id_column] in names] == unchanged

        lan_row = only(database, "lan_events", "event_id", renamed_lan)
        del lan_row["updated_at"]
        assert lan_row == {
            **{key: value for key, value in OLD_LAN.items() if key != "updated_at"},
            "event_id": renamed_lan,
            "drop_val": True,
            "name": "Renamed",
            "path": "/frag-2",
            "verified": False,
            # It starts with its new bracket.
            "date": "October 31 - November 1, 2026",
        }
        lan_row = only(database, "lan_events", "event_id", new_lan.event_id)
        assert {
            key: lan_row[key]
            for key in ("name", "path", "date", "game", "status", "archived", "url", "lat")
        } == {
            "name": "New LAN",
            "path": "/frag",
            "date": "January 1, 2030",
            "game": "Halo",
            "status": "approved",
            "archived": True,
            "url": "https://example.com",
            "lat": 0.0,
        }

        for event_id, name, path, team_size in (
            (renamed_league, "Renamed", "/ladder-2", "Trios"),
            (new_league, "New League", "/ladder", "4v4"),
        ):
            row = only(database, "league_events", "event_id", event_id)
            assert (row["name"], row["path"], row["team_size"]) == (name, path, team_size)
            assert (row["game"], row["status"]) == ("Halo", "approved")

        def moved_facts(public_id: str) -> Row:
            row = only(database, "bracket_events", "public_id", public_id)
            return {fact: row[fact] for fact in MOVED}

        new_facts = {
            "name": "New Cup",
            "event_type": "lan",
            "host_profile_id": host.profile_id,
            "game_id": games["Rocket League"],
            "team_size": 3,
            "starts_at": datetime(2030, 1, 1, 18, tzinfo=UTC),
            "description": "New.",
            "venue": "Toledo, OH",
            "cancelled_at": None,
            "cancel_reason": None,
            "listed_lan_id": None,
        }
        assert moved_facts(new["lan"]) == new_facts
        assert moved_facts(league_event.public_id) == new_facts | {
            "event_type": "league",
            "host_profile_id": league_event.host.profile_id,
            "game_id": games["Call of Duty"],
            "venue": "",
        }
        cancelled = moved_facts(new["tournament"])
        assert cancelled["cancelled_at"] is not None
        assert cancelled == new_facts | {
            "event_type": "tournament",
            "venue": "",
            "cancelled_at": cancelled["cancelled_at"],
            "cancel_reason": "host",
        }
        assert moved_facts("evt-edited") == new_facts | {
            "name": "Edited Cup",
            "game_id": games["Halo"],
            "team_size": 4,
            "starts_at": datetime(2030, 1, 3, 18, tzinfo=UTC),
            "description": "Edited.",
            "venue": "Dayton, OH",
        }
        built_facts = new_facts | {"game_id": games["Halo"], "team_size": 2, "description": ""}
        assert moved_facts(built[renamed_lan]) == built_facts | {
            "name": "Renamed",
            "host_profile_id": None,
            "starts_at": datetime(2026, 10, 31, 15, tzinfo=UTC),
            "venue": "Columbus, OH",
            "listed_lan_id": renamed_lan,
        }
        cancelled = moved_facts(built[new_lan.event_id])
        assert cancelled["cancelled_at"] is not None
        assert cancelled == built_facts | {
            "name": "New LAN",
            "venue": "Testville",
            "cancelled_at": cancelled["cancelled_at"],
            "cancel_reason": "host",
            "listed_lan_id": new_lan.event_id,
        }

        # Only listings have an events row again, with no more than an id, an owner and a type.
        events = database.rows("SELECT * FROM public.events")
        assert {row["event_type"] for row in events} == {"LAN", "LEAGUE", "WAGER", "XP"}
        assert {row["id"] for row in events} == {
            *(uuid.UUID(row["id"]) for row in before["events"]),
            new_lan.event_id,
            new_league,
        }
        assert set(events[0]) == {"id", "user_id", "event_type"}
