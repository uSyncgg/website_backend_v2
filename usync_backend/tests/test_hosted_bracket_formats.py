from typing import Any

import httpx

from tests.support.accounts import Account, create_account

# Hosts' format list and hosted event creation leave out listed-only formats, such as
# Groups + Double Elimination (#160).


async def post_event(client: httpx.AsyncClient, host: Account, fmt: str) -> httpx.Response:
    body: dict[str, Any] = {
        "hostProfile": host.profile_public_id,
        "name": "Friday Night Halo",
        "eventType": "tournament",
        "game": "halo",
        "gameTitle": "halo_combat_evolved",
        "format": fmt,
        "teamSize": "4v4",
        "bestOf": 3,
        "startsAt": "2030-01-01T18:00:00Z",
    }
    return await client.post("/brackets", json=body, headers=host.headers)


async def test_hosts_format_list_leaves_out_listed_only_formats(client: httpx.AsyncClient):
    meta = await client.get("/brackets/meta")

    assert meta.status_code == 200, meta.text
    assert [f["key"] for f in meta.json()["formats"]] == [
        "single_elim",
        "double_elim",
        "round_robin",
        "swiss",
    ]


async def test_hosts_cant_create_an_event_with_a_listed_only_format(client: httpx.AsyncClient):
    host = await create_account("host")

    refused = await post_event(client, host, "groups_double_elim")
    allowed = await post_event(client, host, "double_elim")

    assert refused.status_code == 422, refused.text
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["format"] == "double_elim"
