from unittest.mock import ANY

import httpx

from tests.support.event_issues import (
    dismiss_event_issue,
    event_issue_queue,
    let_no_shows_be_reported,
    report_conflicting_scores,
    report_no_show,
)
from tests.support.hosted_events import live_event
from tests.support.responses import api_schemas, json_object

# The API drops any field its response types leave out, without an error. So these check exactly
# what the Event Issue Queue contains.


async def test_a_disputed_score_shows_the_host_both_reports_open_and_closed(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client)
    first, second = entries[0], entries[3]
    issue_id = await report_conflicting_scores(client, event, entries)

    queue = await event_issue_queue(client, event, event.host)

    dispute = {
        "id": ANY,
        "type": "dispute",
        "label": "Disputed score",
        "status": "open",
        "matchId": "r0m0",
        "raisedBy": None,
        "data": {
            "summary": f"{first.team.name} vs {second.team.name}: each side says it won.",
            "reports": {
                str(first.id): {"scoreA": 2, "scoreB": 1},
                str(second.id): {"scoreA": 0, "scoreB": 2},
            },
        },
        "createdAt": ANY,
        "claimedBy": None,
        "claimedAt": None,
        "closedBy": None,
        "closedAt": None,
    }
    assert queue == {"open": [dispute], "closed": []}

    dismissed = await dismiss_event_issue(client, event, issue_id, event.host)

    closed = {"status": "dismissed", "closedBy": event.host.username, "closedAt": ANY}
    assert json_object(dismissed) == {"open": [], "closed": [dispute | closed]}


async def test_a_no_show_names_the_entrant_it_is_against(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    first, second = entries[0], entries[3]
    await let_no_shows_be_reported(event)
    reported = await report_no_show(client, event, "r0m0", first.team.captain)
    assert reported.status_code == 200, reported.text

    queue = await event_issue_queue(client, event, event.host)

    [issue] = queue["open"]
    assert (issue["type"], issue["raisedBy"]) == ("no_show", first.team.name)
    assert issue["data"] == {
        "summary": f"{first.team.name} says {second.team.name} didn't show up.",
        "against": str(second.id),
    }


async def test_the_api_schema_describes_an_event_issues_data(client: httpx.AsyncClient):
    schemas = await api_schemas(client)

    data = schemas["IssueOut"]["properties"]["data"]
    assert data == {"$ref": "#/components/schemas/IssueData"}
    assert set(schemas["IssueData"]["properties"]) == {"summary", "reports", "against"}
    assert "required" not in schemas["IssueData"]
