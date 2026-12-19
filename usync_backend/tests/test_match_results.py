from typing import Any

import httpx

from tests.support.accounts import Account
from tests.support.hosted_events import (
    Entry,
    HostedEvent,
    event_page,
    live_event,
    report_result,
    report_score,
    rule_on_match,
)

# How a hosted match gets its result: the sides' reports, disputes, the host's and event admins'
# rulings and reverts, through to a completed bracket. In live_event, r0m0 is the 1st entry against
# the 4th and r0m1 the 2nd against the 3rd; their winners meet in the final, r1m0.


async def decide(
    client: httpx.AsyncClient,
    event: HostedEvent,
    match: str,
    sides: tuple[Entry, Entry],
    score: tuple[int, int],
) -> None:
    """Both sides report the same score: the first's captain, then a picked player of the other."""

    first, second = sides
    for account in (first.team.captain, second.team.players[1]):
        reported = await report_result(client, event, account, match, *score)
        assert reported.status_code == 200, reported.text


async def dispute(
    client: httpx.AsyncClient, event: HostedEvent, match: str, account: Account
) -> httpx.Response:
    return await client.post(
        f"/brackets/{event.public_id}/matches/{match}/dispute", headers=account.headers
    )


def assert_refused(response: httpx.Response, status_code: int, detail: str) -> None:
    assert response.status_code == status_code, response.text
    assert response.json()["detail"] == detail


def built_match(page: dict[str, Any], round_: int, slot: int) -> dict[str, Any]:
    match: dict[str, Any] = page["bracket"]["built"]["rounds"][round_][slot]
    return match


async def semifinals_decided(
    client: httpx.AsyncClient,
) -> tuple[HostedEvent, list[Entry]]:
    """A Bo3 event with a Bo5 final, whose 1st and 2nd entries won r0m0 and r0m1 by reports."""

    event, entries = await live_event(client, final_best_of=5)
    first, second, third, fourth = entries
    await decide(client, event, "r0m0", (first, fourth), (2, 1))
    await decide(client, event, "r0m1", (second, third), (2, 0))
    return event, entries


async def disputed_after_advancing(
    client: httpx.AsyncClient,
) -> tuple[HostedEvent, list[Entry]]:
    """semifinals_decided, then the 4th entry disputes losing r0m0 within the Dispute Window."""

    event, entries = await semifinals_decided(client)
    disputed = await dispute(client, event, "r0m0", entries[3].team.captain)
    assert disputed.status_code == 200, disputed.text
    return event, entries


# ---- reporting -------------------------------------------------------------------


async def test_a_score_that_cant_end_a_best_of_3_is_refused(client: httpx.AsyncClient):
    event, entries = await live_event(client)

    reported = await report_result(client, event, entries[0].team.captain, "r0m0", 3, 0)

    assert_refused(
        reported, 422, "This match is best of 3: the winner needs exactly 2, the loser fewer."
    )


async def test_reports_naming_the_same_winner_decide_the_match_with_the_first_reports_score(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client)
    first, fourth = entries[0], entries[3]
    await report_score(client, event, first, 2, 1)
    second_report = await report_result(client, event, fourth.team.players[1], "r0m0", 2, 0)
    assert second_report.status_code == 200, second_report.text

    page = await event_page(client, event)

    assert page["bracket"]["matches"]["r0m0"]["state"] == "complete"
    decided = built_match(page, 0, 0)
    assert (decided["winner"], decided["scoreA"], decided["scoreB"]) == (str(first.id), 2, 1)
    assert built_match(page, 1, 0)["a"] == str(first.id)


async def test_reports_naming_different_winners_dispute_the_match_and_stop_further_reports(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client)
    first, fourth = entries[0], entries[3]
    await report_score(client, event, first, 2, 1)
    await report_score(client, event, fourth, 0, 2)

    page = await event_page(client, event)
    reported_again = await report_result(client, event, first.team.captain, "r0m0", 2, 0)

    assert page["bracket"]["matches"]["r0m0"]["state"] == "disputed"
    assert_refused(
        reported_again, 409, "This match is disputed. The host or an admin will decide it."
    )


# ---- rulings and disputes after advancing ----------------------------------------


async def test_a_ruled_match_cant_be_disputed(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    awarded = await rule_on_match(
        client, event.public_id, "r0m0", {"action": "award", "scoreA": 2, "scoreB": 0}, event.host
    )
    assert awarded.status_code == 200, awarded.text

    disputed = await dispute(client, event, "r0m0", entries[3].team.captain)

    assert_refused(disputed, 409, "This result was decided by the host or an admin, so it's final.")


async def test_a_dispute_after_advancing_freezes_the_next_match(client: httpx.AsyncClient):
    event, entries = await disputed_after_advancing(client)

    page = await event_page(client, event)
    reported = await report_result(client, event, entries[1].team.captain, "r1m0", 3, 0)

    assert built_match(page, 1, 0)["locked"] is True
    assert page["bracket"]["matches"]["r1m0"]["state"] == "locked"
    assert_refused(
        reported,
        409,
        "This match is on hold while a dispute about the match before it is reviewed.",
    )


async def test_a_side_can_dispute_a_match_only_once(client: httpx.AsyncClient):
    event, entries = await disputed_after_advancing(client)

    disputed_again = await dispute(client, event, "r0m0", entries[3].team.players[1])

    assert_refused(disputed_again, 409, "You've already disputed this match.")


async def test_awarding_the_disputed_match_to_the_other_side_moves_it_on_and_unfreezes_the_next(
    client: httpx.AsyncClient, fake_realtime: None
):
    event, entries = await disputed_after_advancing(client)
    fourth = entries[3]

    awarded = await rule_on_match(
        client, event.public_id, "r0m0", {"action": "award", "scoreA": 1, "scoreB": 2}, event.host
    )

    assert awarded.status_code == 200, awarded.text
    final = built_match(awarded.json(), 1, 0)
    assert (final["a"], final["locked"]) == (str(fourth.id), False)
    assert awarded.json()["bracket"]["matches"]["r1m0"]["state"] == "ready"


async def test_reverting_a_ruling_puts_the_earlier_winner_back_in_the_bracket(
    client: httpx.AsyncClient, fake_realtime: None
):
    event, entries = await disputed_after_advancing(client)
    first = entries[0]
    awarded = await rule_on_match(
        client, event.public_id, "r0m0", {"action": "award", "scoreA": 1, "scoreB": 2}, event.host
    )
    assert awarded.status_code == 200, awarded.text
    decisions_url = f"/brackets/{event.public_id}/decisions"
    decisions = await client.get(decisions_url, headers=event.host.headers)
    assert decisions.status_code == 200, decisions.text

    reverted = await client.post(
        f"{decisions_url}/{decisions.json()[0]['id']}/revert", headers=event.host.headers
    )

    assert reverted.status_code == 200, reverted.text
    page = reverted.json()
    assert built_match(page, 0, 0)["winner"] == str(first.id)
    assert built_match(page, 1, 0)["a"] == str(first.id)


# ---- the final -------------------------------------------------------------------


async def test_the_final_is_played_to_the_events_finals_best_of(client: httpx.AsyncClient):
    event, entries = await semifinals_decided(client)

    page = await event_page(client, event)
    reported = await report_result(client, event, entries[0].team.captain, "r1m0", 2, 0)

    assert (built_match(page, 0, 0)["bestOf"], built_match(page, 1, 0)["bestOf"]) == (3, 5)
    assert_refused(
        reported, 422, "This match is best of 5: the winner needs exactly 3, the loser fewer."
    )


async def test_both_sides_agreeing_on_the_final_completes_the_bracket_with_standings(
    client: httpx.AsyncClient,
):
    event, entries = await semifinals_decided(client)
    first, second, third, fourth = entries
    await decide(client, event, "r1m0", (first, second), (3, 1))

    page = await event_page(client, event)

    assert page["stage"] == "complete"
    # The semifinal loser who lost to the champion places 3rd, the other 4th.
    assert page["bracket"]["built"]["placements"] == [str(first.id), str(second.id), str(fourth.id)]
    placements = {}
    for entry in entries:
        entered = await client.get("/brackets/entered", headers=entry.team.players[1].headers)
        assert entered.status_code == 200, entered.text
        [summary] = entered.json()["events"]
        assert summary["winner"] == first.team.name
        placements[entry] = summary["viewerPlace"]
    assert placements == {first: 1, second: 2, fourth: 3, third: 4}


async def test_ruling_on_a_decided_match_is_refused_once_the_match_it_fed_is_played(
    client: httpx.AsyncClient,
):
    event, entries = await semifinals_decided(client)
    await decide(client, event, "r1m0", (entries[0], entries[1]), (3, 1))

    cleared = await rule_on_match(client, event.public_id, "r0m0", {"action": "clear"}, event.host)

    assert_refused(cleared, 409, "The match this one fed has been played. Clear that match first.")
