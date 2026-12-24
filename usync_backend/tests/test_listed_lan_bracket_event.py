from datetime import UTC, date, datetime

import httpx
import pytest

from app.core.db import AsyncSessionLocal
from app.models.host_data import Events
from tests.support.accounts import Account, create_account, create_staff
from tests.support.event_records import is_stored, stored_event
from tests.support.hosted_events import create_event, event_page
from tests.support.listed_brackets import create_bracket, list_entrants
from tests.support.passes import Lan, add_tier, create_lan

# A staff-built bracket is on its listed LAN's own event, so the two share a start time, a team
# size and a host.

LATE = "2030-01-04T06:00:00Z"  # 1 AM at the venue, the day after the LAN ends.
LATE_REFUSAL = "This event ends on January 3, 2030, so it can't start after that."


async def three_day_lan(*, host: Account | None = None) -> Lan:
    """Jan 1 to 3, 2030 in New York, with a pass for teams of 4."""

    lan = await create_lan(first_day=date(2030, 1, 1), last_day=date(2030, 1, 3), host=host)
    await add_tier(lan, requires_team=True, team_size=4)
    return lan


async def build(
    client: httpx.AsyncClient, staff: Account, lan: Lan, starts_at: str = "2030-01-01T18:00:00Z"
) -> str:
    created = await create_bracket(client, staff, lan, starts_at=starts_at)
    assert created.status_code == 201, created.text
    return created.json()["public_id"]


async def shown_dates(client: httpx.AsyncClient, lan: Lan) -> str:
    page = await client.get(f"/events/lans/{lan.slug}/information")
    assert page.status_code == 200, page.text
    return page.json()["date"]


async def delay(
    client: httpx.AsyncClient, staff: Account, public_id: str, starts_at: str
) -> httpx.Response:
    return await client.post(
        f"/brackets/{public_id}/delays",
        json={"startsAt": starts_at, "reason": "Venue opens late"},
        headers=staff.headers,
    )


# ---- dates -----------------------------------------------------------------------


async def test_the_lan_takes_its_brackets_start_time_and_team_size(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await three_day_lan()

    public_id = await build(client, staff, lan, "2030-01-01T15:30:00Z")

    event = await stored_event(public_id)
    assert (event.id, event.hosting) == (lan.event_id, "listed")
    assert (event.starts_at, event.team_size) == (datetime(2030, 1, 1, 15, 30, tzinfo=UTC), 4)
    assert await shown_dates(client, lan) == "January 1 - 3, 2030"

    delayed = await delay(client, staff, public_id, "2030-01-01T17:00:00Z")

    assert delayed.status_code == 200, delayed.text
    assert (await stored_event(public_id)).starts_at == datetime(2030, 1, 1, 17, tzinfo=UTC)


@pytest.mark.parametrize(
    ("starts_at", "dates"),
    [
        ("2029-12-31T18:00:00Z", "December 31, 2029 - January 3, 2030"),
        ("2030-01-02T18:00:00Z", "January 2 - 3, 2030"),
        # Still the last day at the venue, though already the next one in UTC.
        ("2030-01-04T04:00:00Z", "January 3, 2030"),
    ],
)
async def test_a_bracket_that_starts_on_another_day_moves_the_lans_first_day(
    client: httpx.AsyncClient, starts_at: str, dates: str
):
    staff = await create_staff(can_manage_money=False)
    lan = await three_day_lan()

    await build(client, staff, lan, starts_at)

    assert await shown_dates(client, lan) == dates


async def test_a_bracket_cant_start_after_its_lan_ends(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await three_day_lan()

    late = await create_bracket(client, staff, lan, starts_at=LATE)

    assert (late.status_code, late.json()["detail"]) == (422, LATE_REFUSAL)
    page = await client.get(f"/admin/passes/events/{lan.event_id}", headers=staff.headers)
    assert page.json()["bracket"] is None
    public_id = await build(client, staff, lan)

    delayed = await delay(client, staff, public_id, LATE)

    assert (delayed.status_code, delayed.json()["detail"]) == (422, LATE_REFUSAL)
    bracket = await event_page(client, public_id)
    assert (bracket["startsAt"], bracket["delays"]) == ("2030-01-01T18:00:00+00:00", [])
    assert await shown_dates(client, lan) == "January 1 - 3, 2030"


# ---- building another bracket ------------------------------------------------------


async def test_another_bracket_can_be_built_once_the_first_is_deleted(client: httpx.AsyncClient):
    staff, host = await create_staff(can_manage_money=False), await create_account("host")
    lan = await three_day_lan(host=host)
    first = await build(client, staff, lan)
    deleted = await client.delete(f"/brackets/{first}", headers=(await create_staff()).headers)
    assert deleted.status_code == 204, deleted.text

    second = await build(client, staff, lan, "2030-01-02T18:00:00Z")

    assert await is_stored(lan.event_id, first) == (True, False)
    assert (await event_page(client, second))["hostProfile"] == host.profile_public_id


async def test_a_cancelled_bracket_stays_its_lans_only_one(client: httpx.AsyncClient):
    staff, host = await create_staff(can_manage_money=False), await create_account("host")
    lan = await three_day_lan(host=host)
    public_id = await build(client, staff, lan)
    cancelled = await client.post(f"/brackets/{public_id}/cancel", headers=host.headers)
    assert cancelled.status_code == 200, cancelled.text

    again = await create_bracket(client, staff, lan)

    assert again.status_code == 409
    event = await stored_event(public_id)
    assert event.cancelled_at is not None
    assert event.cancel_reason == "host"
    assert await shown_dates(client, lan) == "January 1 - 3, 2030"


async def test_a_cancelled_lan_cant_have_another_bracket_once_its_first_is_gone(
    client: httpx.AsyncClient,
):
    staff, host = await create_staff(can_manage_money=False), await create_account("host")
    lan = await three_day_lan(host=host)
    first = await build(client, staff, lan)
    # Deleted before the cancel: a cancelled LAN's bracket can't be deleted on its own.
    money_staff = await create_staff()
    deleted = await client.delete(f"/brackets/{first}", headers=money_staff.headers)
    assert deleted.status_code == 204, deleted.text
    assert await is_stored(lan.event_id, first) == (True, False)
    cancelled = await client.post(f"/events/{lan.event_id}/cancel", headers=host.headers)
    assert cancelled.status_code == 200, cancelled.text

    second = await create_bracket(client, staff, lan)

    assert second.status_code == 409, second.text
    page = await client.get(f"/events/lans/{lan.slug}/information")
    assert page.json()["stage"] == "cancelled"


async def test_a_lan_cancelled_with_no_reason_has_a_cancelled_bracket(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await three_day_lan()
    public_id = await build(client, staff, lan)
    # As LANs were before hosts could cancel them.
    cancelled_at = datetime(2029, 12, 1, tzinfo=UTC)
    async with AsyncSessionLocal.begin() as db:
        (await db.get_one(Events, lan.event_id)).cancelled_at = cancelled_at

    page = await event_page(client, public_id)
    assert page["stage"] == "cancelled"
    assert datetime.fromisoformat(page["money"]["cancelledAt"]) == cancelled_at
    refused = await delay(client, staff, public_id, "2030-01-01T19:00:00Z")
    assert (refused.status_code, refused.json()["detail"]) == (409, "This event was cancelled.")


# ---- only a listed LAN's bracket ---------------------------------------------------


async def test_a_hosted_event_has_no_staff_built_bracket(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    hosted = await create_event()
    hosted_lan = Lan(event_id=(await stored_event(hosted.public_id)).id, slug="hosted")

    entrants = await list_entrants(client, staff, hosted_lan)
    built = await create_bracket(client, staff, hosted_lan)

    assert (entrants.status_code, built.status_code) == (404, 404)
