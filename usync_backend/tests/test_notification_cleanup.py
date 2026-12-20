from datetime import timedelta

import httpx

from app.services.sweeper import sweep_once
from tests.support.hosted_events import live_event, report_score
from tests.support.notifications import (
    backdate_notifications,
    notifications,
    read_all_notifications,
)


async def test_a_read_notification_is_deleted_90_days_after_it_was_read(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client)
    captain = entries[3].team.captain
    await read_all_notifications(client, captain)
    await backdate_notifications(captain, by=timedelta(days=2))
    await report_score(client, event, entries[0], 2, 1)
    await read_all_notifications(client, captain)
    await report_score(client, event, entries[3], 0, 2)
    await backdate_notifications(captain, by=timedelta(days=89))

    await sweep_once()

    assert set(await notifications(client, captain)) == {"opponent_reported", "score_disputed"}
