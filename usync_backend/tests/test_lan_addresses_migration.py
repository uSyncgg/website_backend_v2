from collections.abc import Iterator

import httpx
import pytest

from tests.support.migration_events import add_listed_lan
from tests.support.migrations import MigrationDatabase, database_at
from tests.support.responses import json_object

# The migration that gives lan_events a typed address, a matched address and a pin state.

BEFORE = "a9d3c6e1f748"
AFTER = "c3e8b5d2a917"


@pytest.fixture
def database() -> Iterator[MigrationDatabase]:
    with database_at(BEFORE) as database:
        yield database


async def test_lans_from_before_addresses_read_as_they_did(
    client: httpx.AsyncClient, database: MigrationDatabase
):
    pinned = add_listed_lan(database, "/pinned")
    database.execute(
        "UPDATE public.lan_events SET lat = 39.5, long = -83.5 WHERE event_id = %s", [pinned]
    )
    add_listed_lan(database, "/without-pin")
    before = database.snapshot()

    database.upgrade(AFTER)

    unused = {"typed_address": None, "matched_address": None, "pin_state": None}
    after = database.snapshot("lan_events")["lan_events"]
    assert after == [lan | unused for lan in before["lan_events"]]
    # The app reads the newest schema.
    database.upgrade("head")
    for path, pin in (("pinned", (39.5, -83.5)), ("without-pin", (0, 0))):
        page = json_object(await client.get(f"/events/lans/{path}/information"))
        assert (page["location"], page["lat"], page["long"]) == ("Columbus, OH", *pin)
        assert page["date"] == "October 30 - November 1, 2026"

    database.downgrade(BEFORE)
    assert database.snapshot() == before
