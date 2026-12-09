from typing import Any

import httpx

from tests.support.accounts import Account, create_staff
from tests.support.passes import add_tier, create_lan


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
