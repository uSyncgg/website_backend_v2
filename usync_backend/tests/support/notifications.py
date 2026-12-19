from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import update

from app.core.db import AsyncSessionLocal
from app.models.brackets import Notifications
from tests.support.accounts import Account


async def notifications(client: httpx.AsyncClient, account: Account) -> dict[str, Any]:
    """What the account was told, by notification type."""

    response = await client.get("/notifications", headers=account.headers)
    assert response.status_code == 200, response.text
    listed = response.json()
    by_type = {notification["type"]: notification["data"] for notification in listed}
    assert len(by_type) == len(listed)
    return by_type


async def read_all_notifications(client: httpx.AsyncClient, account: Account) -> None:
    response = await client.post("/notifications/read", json={}, headers=account.headers)
    assert response.status_code == 200, response.text


async def let_notifications_age(account: Account, time: timedelta) -> None:
    """Moves when each of the account's notifications was sent, and read, that much further back."""

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(Notifications)
            .where(Notifications.account_id == account.id)
            .values(
                created_at=Notifications.created_at - time,
                read_at=Notifications.read_at - time,
            )
        )
