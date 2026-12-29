import asyncio
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest

from app.core import clock
from app.core.db import AsyncSessionLocal
from app.models.host_data import EventDrafts
from app.services.sweeper import sweep_once
from tests.support.accounts import Account, create_account
from tests.support.event_drafts import (
    draft_ids,
    save,
    saved_form,
    start_draft,
    start_outdated_draft,
)
from tests.support.login import login_token
from tests.support.responses import assert_refused, json_list, json_object

# A host starting a Draft Event, saving it bit by bit, and coming back to it.


async def discard(client: httpx.AsyncClient, host: Account, draft_id: str) -> httpx.Response:
    return await client.delete(f"/event-drafts/{draft_id}", headers=host.headers)


async def test_a_host_reopens_a_draft_event_as_they_left_it(client: httpx.AsyncClient):
    host = await create_account("host")

    draft_id = await start_draft(client, host, name="Friday Cup", startsAt="2030-01-01T18:00:00Z")

    assert uuid.UUID(draft_id)
    assert await saved_form(client, host, draft_id) == {
        "name": "Friday Cup",
        "startsAt": "2030-01-01T18:00:00Z",
    }


async def test_a_draft_event_can_start_empty(client: httpx.AsyncClient):
    host = await create_account("host")

    started = json_object(await client.post("/event-drafts", headers=host.headers), 201)

    assert started["form"] == {}
    assert await saved_form(client, host, started["id"]) == {}


async def test_saving_changes_only_the_fields_sent(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_draft(
        client,
        host,
        name="Friday Cup",
        description="Bring a pad.",
        restrictions=["No pros", "NA only"],
    )

    saved = json_object(
        await save(client, host, draft_id, description=None, restrictions=["18+"], bestOf=5)
    )

    expected = {"name": "Friday Cup", "restrictions": ["18+"], "bestOf": 5}
    assert saved["form"] == expected
    assert await saved_form(client, host, draft_id) == expected


async def test_two_tabs_saving_at_once_both_keep_their_fields(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_draft(client, host)

    tabs = await asyncio.gather(
        save(client, host, draft_id, name="Friday Cup"),
        save(client, host, draft_id, bestOf=5),
    )

    assert [tab.status_code for tab in tabs] == [200, 200]
    assert await saved_form(client, host, draft_id) == {"name": "Friday Cup", "bestOf": 5}


async def test_switching_hosting_keeps_the_other_kinds_fields(client: httpx.AsyncClient):
    host = await create_account("host")
    hosted = {
        "hosting": "hosted",
        "eventType": "tournament",
        "hostProfile": host.profile_public_id,
        "admins": ["not-a-profile"],
        "format": "single_elim",
        "teamSize": "4v4",
        "minEntrants": 8,
        "maxEntrants": 4,
        "entryFeeCents": 500,
        "prizeFunding": "entry_funded",
        "payoutStructure": [7_000, 3_000],
        "noShowMinutes": 15,
        "signupForm": {"playerFields": ["Discord"]},
        "payments": {"enabled": False, "tiers": []},
    }
    listed = {
        "hosting": "listed",
        "eventType": "convention",
        "externalUrl": "https://example.gg/friday-cup",
        "prizeCents": 100_000,
        "prizeBasis": "entrant_based",
        "regions": ["NA", "EU"],
        "skills": ["Amateur"],
        "address": "400 N High St, Columbus, OH",
        "endDate": "2030-01-02",
        "timezone": "America/New_York",
        "bannerImg": "banner.png",
        "headerImg": "header.png",
    }
    draft_id = await start_draft(client, host, **hosted)

    switched = await save(client, host, draft_id, **listed)

    assert switched.status_code == 200, switched.text
    assert await saved_form(client, host, draft_id) == hosted | listed


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("nmae", "Friday Cup"),
        ("registrationOpen", True),
        ("hosting", "elsewhere"),
        ("eventType", "WAGER"),
        ("name", "x" * 81),
        ("bestOf", 10),
        ("teamSize", "11v11"),
        ("entryFeeCents", -1),
        ("prizeCents", -1),
        ("admins", ["someone"] * 11),
        ("regions", ["NA", "MARS"]),
        ("startsAt", "2030-01-01T18:00:00"),
        ("timezone", "Ohio"),
        # The server's own setting, which only Python calls a timezone.
        ("timezone", "localtime"),
        ("startsAt", "9999-12-31T23:59:59-05:00"),
        ("startsAt", "0001-01-01T00:00:00+05:00"),
        ("endDate", "9999-12-31"),
        ("endDate", "0001-01-01"),
        ("name", "Friday\x00Cup"),
        ("restrictions", ["No pros", "NA\x00only"]),
        ("payments", {"tiers": [{"name": "VIP\x00"}]}),
        ("signupForm", {"questions": [{"label": "Region\x00"}]}),
        ("externalUrl", "http://example.gg"),
        ("externalUrl", "example.gg/friday-cup"),
        ("externalUrl", "https://example.gg/" + "x" * 2048),
    ],
)
async def test_a_field_that_can_never_be_right_is_refused_by_name(
    client: httpx.AsyncClient, field: str, value: object
):
    host = await create_account("host")
    draft_id = await start_draft(client, host, name="Friday Cup")

    refused = json_object(await save(client, host, draft_id, address="Ohio", **{field: value}), 422)

    assert {problem["loc"][1] for problem in refused["detail"]} == {field}
    assert await saved_form(client, host, draft_id) == {"name": "Friday Cup"}


@pytest.mark.parametrize(
    ("form", "unknown"),
    [
        ({"signupForm": {"playerField": ["Discord"]}}, ["signupForm", "playerField"]),
        (
            {"signupForm": {"questions": [{"label": "Region", "optoins": "NA, EU"}]}},
            ["signupForm", "questions", 0, "optoins"],
        ),
        ({"payments": {"enable": True}}, ["payments", "enable"]),
        (
            {"payments": {"tiers": [{"name": "VIP", "prcie": "25"}]}},
            ["payments", "tiers", 0, "prcie"],
        ),
    ],
)
async def test_an_unknown_field_inside_another_is_refused_instead_of_dropped(
    client: httpx.AsyncClient, form: dict[str, Any], unknown: list[str | int]
):
    host = await create_account("host")
    saved = {
        "signupForm": {"playerFields": ["Discord"]},
        "payments": {"enabled": True, "tiers": [{"name": "Regular", "price": "20"}]},
    }
    draft_id = await start_draft(client, host, **saved)

    started = json_object(await client.post("/event-drafts", json=form, headers=host.headers), 422)
    changed = json_object(await save(client, host, draft_id, **form), 422)

    for refused in (started, changed):
        assert [problem["loc"] for problem in refused["detail"]] == [["body", *unknown]]
    assert await saved_form(client, host, draft_id) == saved
    assert await draft_ids(client, host) == [draft_id]


async def test_a_host_lists_their_draft_events_newest_edit_first(client: httpx.AsyncClient):
    host = await create_account("host")
    await start_draft(client, await create_account("host"), name="Someone else's")
    first, second, third = [
        await start_draft(client, host, name=name) for name in ("One", "Two", "Three")
    ]

    await save(client, host, first, name="One, edited")

    assert await draft_ids(client, host) == [first, third, second]


async def test_a_discarded_draft_event_is_gone(client: httpx.AsyncClient):
    host = await create_account("host")
    kept, discarded = [await start_draft(client, host) for _ in range(2)]

    assert (await discard(client, host, discarded)).status_code == 204

    assert await draft_ids(client, host) == [kept]
    assert_refused(await discard(client, host, discarded), 404, "Draft event not found.")


async def test_another_account_cant_find_a_draft_event(client: httpx.AsyncClient):
    host, other = await create_account("host"), await create_account("host")
    draft_id = await start_draft(client, host, name="Friday Cup")

    opened = await client.get(f"/event-drafts/{draft_id}", headers=other.headers)

    assert_refused(opened, 404, "Draft event not found.")
    saved = await save(client, other, draft_id, name="Mine now")
    assert_refused(saved, 404, "Draft event not found.")
    assert_refused(await discard(client, other, draft_id), 404, "Draft event not found.")
    assert await saved_form(client, host, draft_id) == {"name": "Friday Cup"}


async def test_an_account_can_have_ten_draft_events(client: httpx.AsyncClient):
    host = await create_account("host")
    for _ in range(9):
        await start_draft(client, host)

    # At once, so neither can count the drafts before the other adds its own.
    tabs = await asyncio.gather(
        *(client.post("/event-drafts", headers=host.headers) for _ in range(2))
    )

    assert sorted(tab.status_code for tab in tabs) == [201, 409]
    refused = await client.post("/event-drafts", headers=host.headers)
    assert_refused(
        refused, 409, "You can have up to 10 draft events. Publish or delete one to start another."
    )
    await start_draft(client, await create_account("host"))
    await discard(client, host, (await draft_ids(client, host))[0])
    await start_draft(client, host)


async def test_someone_with_no_account_yet_cant_start_a_draft_event(client: httpx.AsyncClient):
    token = login_token(uuid.uuid4(), "new@example.com")

    refused = await client.post("/event-drafts", headers={"Authorization": f"Bearer {token}"})

    assert_refused(refused, 404, "Profile not completed.")


async def test_drafts_can_be_saved_more_often_than_started(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_draft(client, host)

    saves = [(await save(client, host, draft_id, bestOf=3)).status_code for _ in range(61)]
    starts = [
        (await client.post("/event-drafts", headers=host.headers)).status_code for _ in range(60)
    ]

    assert saves == [200] * 61
    assert starts == [201] * 9 + [409] * 50 + [429]


async def test_a_draft_event_from_before_the_form_changed_still_opens(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_outdated_draft(
        host, {"name": "Friday Cup", "bestOf": 99, "renamedField": "old"}
    )

    assert await saved_form(client, host, draft_id) == {"name": "Friday Cup"}
    assert await draft_ids(client, host) == [draft_id]


async def draft_last_edited(host: Account, days_ago: int) -> str:
    """The id of a new draft the host last edited that many days ago."""

    # Added already backdated, because the database resets the time on any update.
    async with AsyncSessionLocal.begin() as db:
        draft = EventDrafts(
            user_id=host.id,
            form={"name": "Friday Cup"},
            updated_at=clock.now() - timedelta(days=days_ago),
        )
        db.add(draft)
    return str(draft.id)


async def test_a_draft_event_is_deleted_30_days_after_its_last_edit(client: httpx.AsyncClient):
    host = await create_account("host")
    await draft_last_edited(host, days_ago=31)
    recent = await draft_last_edited(host, days_ago=29)

    await sweep_once()

    assert await draft_ids(client, host) == [recent]


async def test_the_sweeper_doesnt_wait_for_a_draft_event_in_use(client: httpx.AsyncClient):
    host = await create_account("host")
    old = await draft_last_edited(host, days_ago=31)

    # As publishing holds it, while waiting for a wallet the sweeper may have locked.
    async with AsyncSessionLocal.begin() as db:
        await db.get_one(EventDrafts, uuid.UUID(old), with_for_update=True)
        async with asyncio.timeout(10):
            await sweep_once()

    assert await draft_ids(client, host) == [old]
    await sweep_once()
    assert await draft_ids(client, host) == []


async def test_saving_a_draft_event_restarts_its_30_days(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await draft_last_edited(host, days_ago=31)
    assert (await save(client, host, draft_id, bestOf=5)).status_code == 200

    await sweep_once()

    assert await draft_ids(client, host) == [draft_id]


async def test_draft_events_never_show_in_public(client: httpx.AsyncClient):
    host = await create_account("host")
    common = {"name": "Unpublished Cup", "hostProfile": host.profile_public_id}
    details = {"game": "halo", "startsAt": "2030-01-01T18:00:00Z"}
    for hosting in ("listed", "hosted"):
        for event_type in ("tournament", "lan"):
            await start_draft(
                client, host, hosting=hosting, eventType=event_type, **common, **details
            )

    for page in ("lans/Halo", "all_lans", "leagues/Halo"):
        assert json_list(await client.get(f"/events/{page}")) == []
    for event_type in ("tournament", "lan"):
        discover = await client.get(
            "/brackets/discover", params={"game": "halo", "type": event_type}
        )
        assert_no_events(discover)
    assert_no_events(await client.get("/brackets/hosting", headers=host.headers))
    assert_no_events(await client.get(f"/brackets/profile/{host.profile_public_id}"))
    assert "unpublished-cup" not in (await client.get("/sitemap.xml")).text


def assert_no_events(page: httpx.Response) -> None:
    assert json_object(page)["events"] == []
