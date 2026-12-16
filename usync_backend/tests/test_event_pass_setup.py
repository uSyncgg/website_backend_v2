from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.support.accounts import Account, create_account


async def create_event_selling(
    client: httpx.AsyncClient, host: Account, payments: Any
) -> httpx.Response:
    return await client.post(
        "/brackets",
        json={
            "hostProfile": host.profile_public_id,
            "name": "Rocket Night",
            "eventType": "tournament",
            "game": "rocket_league",
            "format": "single_elim",
            "teamSize": "2v2",
            "bestOf": 3,
            "startsAt": (datetime.now(UTC) + timedelta(days=7)).isoformat(),
            "payments": payments,
        },
        headers=host.headers,
    )


async def hosted_events(client: httpx.AsyncClient, host: Account) -> list[dict[str, Any]]:
    page = await client.get("/brackets/hosting", headers=host.headers)
    assert page.status_code == 200, page.text
    return page.json()["events"]


@pytest.mark.parametrize(
    "payments",
    [
        pytest.param({"enabled": False}, id="no passes"),
        pytest.param(
            {
                "enabled": True,
                "notifyEmail": "host@example.com",
                "tiers": [
                    {"name": "Player Pass", "price": "5", "capacity": "16"},
                    {"name": "Spectator", "price": "2.50", "capacity": ""},
                ],
            },
            id="passes",
        ),
    ],
)
async def test_pass_setup_the_create_event_form_sends_is_stored_as_sent(
    client: httpx.AsyncClient, payments: dict[str, Any]
):
    host = await create_account("host")

    created = await create_event_selling(client, host, payments)

    assert created.status_code == 200, created.text
    page = await client.get(f"/brackets/{created.json()['id']}", headers=host.headers)
    assert page.json()["payments"] == payments


@pytest.mark.parametrize(
    "payments",
    [
        pytest.param({"enabled": True, "tiers": [{"name": "Player", "price": 5}]}, id="price"),
        pytest.param(
            {"enabled": True, "tiers": [{"name": "Player", "price": "5", "capacity": 16}]},
            id="capacity",
        ),
        pytest.param({"enabled": "yes"}, id="enabled as text"),
        pytest.param({"enabled": 1}, id="enabled as a number"),
        pytest.param({"enabled": True, "tiers": ["Player"]}, id="tier"),
    ],
)
async def test_badly_shaped_pass_setup_is_refused_and_creates_no_event(
    client: httpx.AsyncClient, payments: dict[str, Any]
):
    host = await create_account("host")

    refused = await create_event_selling(client, host, payments)

    assert refused.status_code == 422
    assert refused.json()["detail"][0]["loc"][:2] == ["body", "payments"]
    assert await hosted_events(client, host) == []


async def test_unknown_keys_in_the_pass_setup_are_ignored(client: httpx.AsyncClient):
    host = await create_account("host")
    tier = {"name": "Player", "price": "5", "capacity": "16"}

    created = await create_event_selling(
        client,
        host,
        {"enabled": True, "currency": "usd", "tiers": [{**tier, "colour": "red"}]},
    )

    assert created.status_code == 200, created.text
    assert created.json()["payments"] == {"enabled": True, "tiers": [tier]}
