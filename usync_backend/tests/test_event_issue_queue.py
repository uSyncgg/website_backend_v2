from datetime import timedelta
from typing import Any

import httpx
import pytest

from app.services.sweeper import sweep_once
from tests.support.event_issues import (
    backdate_claims,
    backdate_ready_matches,
    backdate_reports,
    claim_event_issue,
    dismiss_event_issue,
    event_issue_queue,
    let_no_shows_be_reported,
    report_conflicting_scores,
    report_no_show,
    start_an_hour_ago,
)
from tests.support.hosted_events import add_event_admin, award, live_event, report_score, rule
from tests.support.responses import assert_refused, json_object

# How match problems reach the host and event admins in the Event Issue Queue, and how an Event
# Issue Claim takes and gives back an issue. Time-driven rules go through the sweeper's single pass.


def closed_issues(queue: dict[str, Any]) -> list[tuple[str, str]]:
    """The queue's closed Event Issues, as their type and status."""

    return [(issue["type"], issue["status"]) for issue in queue["closed"]]


# ---- Event Issue Claims ------------------------------------------------------------------


async def test_an_event_issue_claim_takes_the_host_to_its_match_and_a_second_is_refused(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client)
    admin = await add_event_admin(client, event)
    issue_id = await report_conflicting_scores(client, event, entries)

    by_host = await claim_event_issue(client, event, issue_id, event.host)
    by_admin = await claim_event_issue(client, event, issue_id, admin)

    assert json_object(by_host) == {"matchId": "r0m0"}
    assert_refused(by_admin, 409, "Another admin claimed this.")


@pytest.mark.parametrize(("minutes", "status"), [(9, "claimed"), (11, "open")])
async def test_an_event_issue_claim_not_closed_within_10_minutes_goes_back_to_open(
    client: httpx.AsyncClient, minutes: int, status: str
):
    event, entries = await live_event(client)
    issue_id = await report_conflicting_scores(client, event, entries)
    claimed = await claim_event_issue(client, event, issue_id, event.host)
    assert claimed.status_code == 200, claimed.text
    await backdate_claims(event, timedelta(minutes=minutes))

    await sweep_once()

    [issue] = (await event_issue_queue(client, event, event.host))["open"]
    claimed_by = event.host.username if status == "claimed" else None
    assert (issue["status"], issue["claimedBy"]) == (status, claimed_by)


async def test_claiming_a_dismissed_event_issue_says_its_resolved(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    admin = await add_event_admin(client, event)
    issue_id = await report_conflicting_scores(client, event, entries)
    dismissed = await dismiss_event_issue(client, event, issue_id, event.host)
    assert dismissed.status_code == 200, dismissed.text

    claimed = await claim_event_issue(client, event, issue_id, admin)

    assert_refused(claimed, 409, "This notification has been resolved.")


# ---- one-sided reports -------------------------------------------------------------------


async def test_a_report_unanswered_for_5_minutes_is_queued_once(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    await report_score(client, event, entries[0], 2, 1)
    await backdate_reports(event, timedelta(minutes=4))
    await sweep_once()
    assert (await event_issue_queue(client, event, event.host))["open"] == []

    await backdate_reports(event, timedelta(minutes=2))
    await sweep_once()
    await sweep_once()

    [issue] = (await event_issue_queue(client, event, event.host))["open"]
    assert (issue["type"], issue["matchId"], issue["raisedBy"]) == (
        "one_sided_report",
        "r0m0",
        entries[0].team.name,
    )


async def test_the_other_side_agreeing_closes_a_one_sided_report(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    await report_score(client, event, entries[0], 2, 1)
    await backdate_reports(event, timedelta(minutes=6))
    await sweep_once()

    await report_score(client, event, entries[3], 2, 1)

    queue = await event_issue_queue(client, event, event.host)
    assert queue["open"] == []
    assert closed_issues(queue) == [("one_sided_report", "resolved")]


# ---- no-shows ----------------------------------------------------------------------------


async def test_a_no_show_waits_for_its_window_after_the_match_became_ready(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client, no_show_minutes=5)
    await start_an_hour_ago(event)
    captain = entries[0].team.captain

    too_soon = await report_no_show(client, event, "r0m0", captain)
    await backdate_ready_matches(event, timedelta(minutes=6))
    reported = await report_no_show(client, event, "r0m0", captain)

    assert_refused(too_soon, 409, "No-shows can't be reported yet.")
    assert reported.status_code == 200, reported.text


async def test_ruling_on_the_match_resolves_its_no_show(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    await let_no_shows_be_reported(event)
    reported = await report_no_show(client, event, "r0m0", entries[0].team.captain)
    assert reported.status_code == 200, reported.text

    await rule(client, event, "r0m0", award("a", best_of=3) | {"forfeit": True}, event.host)

    queue = await event_issue_queue(client, event, event.host)
    assert queue["open"] == []
    assert closed_issues(queue) == [("no_show", "resolved")]
