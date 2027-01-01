from datetime import timedelta
from typing import Any

import httpx
from sqlalchemy import update

from app.core.db import AsyncSessionLocal
from app.models.brackets import Notifications
from tests.support.accounts import Account
from tests.support.hosted_events import HostedEvent
from tests.support.responses import json_list


async def notifications(
    client: httpx.AsyncClient, account: Account, *, besides: str | None = None
) -> dict[str, Any]:
    """
    What the account was told, by notification type.

    ::param besides a type to leave out, which the test's setup can send more than once
    """

    sent = json_list(await client.get("/notifications", headers=account.headers))
    listed = [notification for notification in sent if notification["type"] != besides]
    by_type = {notification["type"]: notification["data"] for notification in listed}
    assert len(by_type) == len(listed)
    return by_type


def about_event(event: HostedEvent) -> dict[str, str]:
    """What every notification about the event says of it."""

    return {"event_id": event.public_id, "event_name": event.name}


async def read_all_notifications(
    client: httpx.AsyncClient, account: Account
) -> list[dict[str, Any]]:
    """Marks all the account's notifications read. Returns them."""

    return json_list(await client.post("/notifications/read", json={}, headers=account.headers))


async def backdate_notifications(account: Account, by: timedelta) -> None:
    """Moves when each of the account's notifications was sent, and read, that much further back."""

    async with AsyncSessionLocal.begin() as db:
        await db.execute(
            update(Notifications)
            .where(Notifications.account_id == account.id)
            .values(
                created_at=Notifications.created_at - by,
                read_at=Notifications.read_at - by,
            )
        )


async def told_of_staff(client: httpx.AsyncClient, account: Account) -> list[dict[str, Any]]:
    """What the account was told uSync staff did, newest first."""

    listed = json_list(await client.get("/notifications", headers=account.headers))
    return [told["data"] for told in listed if told["type"] == "staff_changed_event"]
