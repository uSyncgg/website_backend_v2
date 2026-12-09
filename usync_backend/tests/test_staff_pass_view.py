import uuid
from typing import Any

import httpx

from tests.support.accounts import Account, create_account, create_staff
from tests.support.fake_stripe import FakeStripe
from tests.support.passes import add_tier, buy_pass, create_lan


async def pass_events(client: httpx.AsyncClient, staff: Account) -> list[dict[str, Any]]:
    response = await client.get("/admin/passes/events", headers=staff.headers)
    assert response.status_code == 200
    return response.json()["events"]


async def test_passes_tab_lists_a_listed_lan_that_sells_passes_with_its_tier_count(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan(name="Basai Crown Series", date="Dec 12-14, 2026")
    await add_tier(lan, tier_name="Spectator")
    await add_tier(lan, tier_name="Team")

    events = await pass_events(client, staff)

    assert events == [
        {
            "id": str(lan.event_id),
            "name": "Basai Crown Series",
            "date": "Dec 12-14, 2026",
            "path": f"/{lan.slug}",
            "tier_count": 2,
        }
    ]


async def test_passes_tab_leaves_out_archived_unpublished_and_passless_listed_lans(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    selling = await create_lan(name="Selling")
    await add_tier(selling)
    archived = await create_lan(name="Archived", archived=True)
    await add_tier(archived)
    unpublished = await create_lan(name="Unpublished", status="pending")
    await add_tier(unpublished)
    await create_lan(name="No passes")

    events = await pass_events(client, staff)

    assert [event["name"] for event in events] == ["Selling"]


async def test_passes_tab_counts_inactive_pass_tiers(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    await add_tier(lan, tier_name="Early bird", is_active=False)
    await add_tier(lan, tier_name="Regular")

    [event] = await pass_events(client, staff)

    assert event["tier_count"] == 2


async def test_passes_tab_lists_listed_lans_whether_or_not_passes_were_sold(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    staff = await create_staff(can_manage_money=False)
    unsold = await create_lan(name="Unsold")
    await add_tier(unsold)
    sold = await create_lan(name="Sold")
    await buy_pass(client, fake_stripe, await add_tier(sold))

    events = await pass_events(client, staff)

    assert [event["name"] for event in events] == ["Sold", "Unsold"]


async def pass_page(
    client: httpx.AsyncClient, headers: dict[str, str], event_id: uuid.UUID | str
) -> httpx.Response:
    return await client.get(f"/admin/passes/events/{event_id}", headers=headers)


async def test_pass_page_shows_the_event_header(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan(name="Basai Crown Series", date="Dec 12-14, 2026")
    await add_tier(lan)

    page = await pass_page(client, staff.headers, lan.event_id)

    assert page.status_code == 200
    assert page.json()["event"] == {
        "id": str(lan.event_id),
        "name": "Basai Crown Series",
        "date": "Dec 12-14, 2026",
        "path": f"/{lan.slug}",
    }


async def test_pass_page_of_an_unknown_event_or_one_without_pass_tiers_is_not_found(
    client: httpx.AsyncClient,
):
    staff = await create_staff(can_manage_money=False)
    passless = await create_lan()

    for event_id in (uuid.uuid4(), passless.event_id):
        page = await pass_page(client, staff.headers, event_id)
        assert page.status_code == 404


async def test_pass_page_still_shows_an_archived_listed_lan(client: httpx.AsyncClient):
    staff = await create_staff(can_manage_money=False)
    lan = await create_lan(name="Last year", archived=True)
    await add_tier(lan)

    page = await pass_page(client, staff.headers, lan.event_id)

    assert page.status_code == 200
    assert page.json()["event"]["name"] == "Last year"


async def test_only_usync_staff_can_see_the_passes_tab_and_pass_pages(
    client: httpx.AsyncClient,
):
    player = await create_account()
    host = await create_account("host")
    lan = await create_lan()
    await add_tier(lan)

    for account in (player, host):
        passes_tab = await client.get("/admin/passes/events", headers=account.headers)
        assert passes_tab.status_code == 403
        assert (await pass_page(client, account.headers, lan.event_id)).status_code == 403
    logged_out_tab = await client.get("/admin/passes/events")

    assert logged_out_tab.status_code == 401
    assert (await pass_page(client, {}, lan.event_id)).status_code == 401
