from typing import Any

import httpx

from tests.support.accounts import Account


async def notifications(client: httpx.AsyncClient, account: Account) -> dict[str, Any]:
    """What the account was told, by notification type."""

    response = await client.get("/notifications", headers=account.headers)
    assert response.status_code == 200, response.text
    listed = response.json()
    by_type = {notification["type"]: notification["data"] for notification in listed}
    assert len(by_type) == len(listed)
    return by_type
