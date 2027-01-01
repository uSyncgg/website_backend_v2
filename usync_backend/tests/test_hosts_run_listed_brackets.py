from dataclasses import dataclass
from typing import Any, Literal

import httpx
import pytest

from tests.support.accounts import Account, create_account, create_staff
from tests.support.audit_log import staff_actions_logged
from tests.support.fake_stripe import FakeStripe
from tests.support.hosted_events import (
    add_event_admin_to,
    award,
    event_page,
    ready_matches,
    rule,
    rule_on_match,
    save_draft_bracket,
    seed_and_publish,
)
from tests.support.listed_brackets import create_bracket, hosts_playoff_url, lan_entrants_url
from tests.support.passes import Lan, Pass, add_tier, buy_pass, create_lan, make_lan_hosted
from tests.support.responses import assert_refused, json_object

# The owner of a listed LAN, and its event admins, run its bracket without uSync staff (#352). Who may
# do each action is in test_event_permissions.py, and the rules staff share in
# test_listed_lan_bracket_entrant_changes.py and test_listed_lan_bracket_groups.py.

Runner = Literal["owner", "event_admin"]
each_runner = pytest.mark.parametrize("runner", ["owner", "event_admin"])


@dataclass(frozen=True)
class RunBracket:
    """A listed LAN's bracket, and who of those running it acts."""

    public_id: str
    lan: Lan
    team_pass: Pass
    account: Account


async def bracket_run_by(client: httpx.AsyncClient, runner: Runner, **settings: Any) -> RunBracket:
    owner = await create_account("host")
    lan = await create_lan(owner=owner, host=owner)
    team_pass = await add_tier(
        lan,
        tier_name="Team Pass",
        price_cents=43210,
        requires_team=True,
        team_size=2,
        custom_fields=[{"key": "phone", "label": "Phone", "type": "text", "required": False}],
    )
    created = json_object(await create_bracket(client, await create_staff(), lan, **settings), 201)
    public_id = created["public_id"]
    account = owner if runner == "owner" else await add_event_admin_to(client, public_id, owner)
    return RunBracket(public_id, lan, team_pass, account)


async def entrant_list(client: httpx.AsyncClient, bracket: RunBracket) -> dict[str, Any]:
    return json_object(await client.get(lan_entrants_url(bracket), headers=bracket.account.headers))


async def add_entrant(
    client: httpx.AsyncClient, bracket: RunBracket, name: str, *gamertags: str
) -> httpx.Response:
    return await client.post(
        lan_entrants_url(bracket),
        json={"name": name, "gamertags": gamertags},
        headers=bracket.account.headers,
    )


async def change_entrant(
    client: httpx.AsyncClient, bracket: RunBracket, entrant_id: str, **change: Any
) -> httpx.Response:
    return await client.patch(
        f"{lan_entrants_url(bracket)}/{entrant_id}", json=change, headers=bracket.account.headers
    )


async def remove_entrant(
    client: httpx.AsyncClient, bracket: RunBracket, entrant_id: str
) -> httpx.Response:
    return await client.delete(
        f"{lan_entrants_url(bracket)}/{entrant_id}", headers=bracket.account.headers
    )


async def reset_published(client: httpx.AsyncClient, bracket: RunBracket) -> httpx.Response:
    return await client.delete(
        f"/brackets/{bracket.public_id}/bracket/published", headers=bracket.account.headers
    )


async def publish_teams(client: httpx.AsyncClient, bracket: RunBracket, count: int) -> None:
    """Adds this many teams by hand, seeds them in that order and publishes."""

    for number in range(1, count + 1):
        json_object(await add_entrant(client, bracket, f"Team {number}"), 201)
    await publish(client, bracket)


async def seeds_of(client: httpx.AsyncClient, bracket: RunBracket) -> list[str]:
    return [entrant["id"] for entrant in (await entrant_list(client, bracket))["entrants"]]


async def publish(client: httpx.AsyncClient, bracket: RunBracket) -> None:
    await seed_and_publish(client, bracket, await seeds_of(client, bracket), bracket.account)


# ---- entrants ------------------------------------------------------------------------------


@each_runner
async def test_whoever_runs_the_lan_manages_its_brackets_entrants(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, runner: Runner
):
    bracket = await bracket_run_by(client, runner)
    for team_name in ("Alpha", "Bravo"):
        await buy_pass(client, fake_stripe, bracket.team_pass, team_name=team_name)
    added = json_object(await add_entrant(client, bracket, "Charlie", "Ace"), 201)
    json_object(await add_entrant(client, bracket, "Delta"), 201)
    ids = {entrant["name"]: entrant["id"] for entrant in added["entrants"]}
    delta = (await entrant_list(client, bracket))["entrants"][-1]["id"]

    json_object(await change_entrant(client, bracket, ids["Alpha"], name="Alpha Esports"))
    json_object(await change_entrant(client, bracket, ids["Bravo"], excluded=True))
    json_object(await remove_entrant(client, bracket, delta))

    assert await entrant_list(client, bracket) == {
        "status": "draft",
        "team_size": 2,
        "entrants": [
            {
                "id": ids["Alpha"],
                "source": "pass_order",
                "name": "Alpha Esports",
                "purchased_name": "Alpha",
                "gamertags": ["Buyer"],
                "excluded": False,
            },
            {
                "id": ids["Bravo"],
                "source": "pass_order",
                "name": "Bravo",
                "purchased_name": "Bravo",
                "gamertags": ["Buyer"],
                "excluded": True,
            },
            {
                "id": ids["Charlie"],
                "source": "hand_added",
                "name": "Charlie",
                "purchased_name": None,
                "gamertags": ["Ace"],
                "excluded": False,
            },
        ],
        "possible_duplicates": [],
    }

    put_back = json_object(await change_entrant(client, bracket, ids["Bravo"], excluded=False))
    assert [entrant["excluded"] for entrant in put_back["entrants"]] == [False, False, False]


@each_runner
async def test_nothing_sent_to_whoever_runs_the_lan_has_a_buyers_details(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, runner: Runner
):
    bracket = await bracket_run_by(client, runner)
    order = await buy_pass(
        client,
        fake_stripe,
        bracket.team_pass,
        team_name="Alpha",
        email="private-buyer@example.com",
        name="PrivateBuyerName",
        org_twitter="@PrivateOrg",
        players=[{"gamertag": "Ace", "socials": {"discord": "private-discord"}}],
        answers={"phone": "private-answer"},
    )
    json_object(await add_entrant(client, bracket, "alpha (3)"), 201)

    listed = await client.get(lan_entrants_url(bracket), headers=bracket.account.headers)
    [alpha, by_hand] = json_object(listed)["entrants"]
    sent = [
        listed,
        await add_entrant(client, bracket, "Bravo"),
        await change_entrant(client, bracket, alpha["id"], name="Alpha Esports"),
        await remove_entrant(client, bracket, by_hand["id"]),
        await client.get(f"/brackets/{bracket.public_id}", headers=bracket.account.headers),
    ]

    private = [
        "private",
        order.id,
        order.payment_intent["id"],
        "43210",
        "432.10",
    ]
    for response in sent:
        assert response.is_success, response.text
        assert "Ace" in response.text
        for detail in private:
            assert detail.lower() not in response.text.lower()


async def test_the_entrant_list_has_the_pass_orders_paid_since_and_flags_likely_duplicates(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await bracket_run_by(client, "event_admin")
    json_object(await add_entrant(client, bracket, "ALPHA"), 201)
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Alpha")

    listed = await entrant_list(client, bracket)

    assert [entrant["name"] for entrant in listed["entrants"]] == ["ALPHA", "Alpha (2)"]
    assert listed["possible_duplicates"] == [
        {"entrant_id": listed["entrants"][1]["id"], "duplicate_of": "ALPHA"}
    ]


@each_runner
async def test_entrants_cant_change_once_the_bracket_is_published(
    client: httpx.AsyncClient, runner: Runner
):
    bracket = await bracket_run_by(client, runner)
    await publish_teams(client, bracket, 2)
    before = await entrant_list(client, bracket)
    entrant_id = before["entrants"][0]["id"]

    for refused in (
        await add_entrant(client, bracket, "Late Team"),
        await change_entrant(client, bracket, entrant_id, name="New"),
        await remove_entrant(client, bracket, entrant_id),
    ):
        assert_refused(
            refused,
            409,
            "The bracket is published, so its entrants can't change. Unpublish it first.",
        )

    assert before["status"] == "published"
    assert await entrant_list(client, bracket) == before


# ---- resetting a published bracket -----------------------------------------------------------


@each_runner
async def test_a_published_bracket_can_be_reset_and_published_again(
    client: httpx.AsyncClient, runner: Runner
):
    bracket = await bracket_run_by(client, runner)
    await publish_teams(client, bracket, 2)

    reset = json_object(await reset_published(client, bracket))

    assert reset["bracket"] is None
    json_object(await add_entrant(client, bracket, "Late Team"), 201)
    await publish(client, bracket)
    page = await event_page(client, bracket.public_id, bracket.account)
    assert page["bracket"]["status"] == "published"
    assert len(page["bracket"]["seeds"]) == 3


@each_runner
async def test_a_bracket_with_a_result_cant_be_reset_and_says_what_to_do_instead(
    client: httpx.AsyncClient, runner: Runner
):
    bracket = await bracket_run_by(client, runner)
    await publish_teams(client, bracket, 4)
    await rule(client, bracket, "r0m0", award("a", best_of=3), bracket.account)

    assert_refused(
        await reset_published(client, bracket),
        409,
        "A match in this bracket already has a result or a report, so it can't be reset. To start "
        "over, the LAN's owner or uSync can delete the bracket instead.",
    )

    page = await event_page(client, bracket.public_id, bracket.account)
    assert page["bracket"]["matches"]["r0m0"]["state"] == "complete"


async def deleted_once_hosted(client: httpx.AsyncClient, bracket: RunBracket) -> httpx.Response:
    """Its owner cancels and deletes the LAN, once uSync hosts it: only a hosted event was ever Live."""

    await make_lan_hosted(bracket.lan)
    url, headers = f"/brackets/{bracket.public_id}", bracket.account.headers
    json_object(await client.post(f"{url}/cancel", headers=headers))
    return await client.delete(url, headers=headers)


async def test_a_reset_by_its_host_still_says_the_event_was_live(client: httpx.AsyncClient):
    bracket = await bracket_run_by(client, "owner")
    await publish_teams(client, bracket, 2)
    json_object(await reset_published(client, bracket))

    # Not something staff did.
    assert await staff_actions_logged("event_bracket_reset") == []
    assert_refused(
        await deleted_once_hosted(client, bracket),
        409,
        "This event went live, so only uSync can delete it. Contact uSync support.",
    )


async def test_throwing_a_draft_away_doesnt_say_the_event_was_live(client: httpx.AsyncClient):
    bracket = await bracket_run_by(client, "owner")
    for name in ("Alpha", "Bravo"):
        json_object(await add_entrant(client, bracket, name), 201)
    seeds = await seeds_of(client, bracket)
    json_object(await save_draft_bracket(client, bracket, seeds, bracket.account))
    json_object(await reset_published(client, bracket))

    assert (await deleted_once_hosted(client, bracket)).status_code == 204


# ---- from the first entrant to the last result -------------------------------------------------


@each_runner
async def test_whoever_runs_the_lan_takes_its_bracket_to_the_last_result_without_staff(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, runner: Runner
):
    bracket = await bracket_run_by(
        client, runner, format="groups_double_elim", group_count=2, group_best_of=3
    )
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Paid Team")
    await publish_teams(client, bracket, 5)
    await play_ready_matches(client, bracket)

    await build_proposed_playoff(client, bracket)
    playoff, headers = hosts_playoff_url(bracket), bracket.account.headers
    assert json_object(await client.delete(playoff, headers=headers))["bracket"]["playoff"] == {
        "built": False,
        "resettable": False,
    }
    await build_proposed_playoff(client, bracket)
    await play_ready_matches(client, bracket)

    final = await event_page(client, bracket.public_id)
    assert final["bracket"]["status"] == "complete"
    assert final["standings"][0]["placement"] == 1


async def play_ready_matches(client: httpx.AsyncClient, bracket: RunBracket) -> None:
    """Awards every match to its first side until none is left to play."""

    while ready := ready_matches(await event_page(client, bracket.public_id, bracket.account)):
        for code in ready:
            ruled = await rule_on_match(client, bracket, code, award("a", 3), bracket.account)
            json_object(ruled)


async def build_proposed_playoff(client: httpx.AsyncClient, bracket: RunBracket) -> None:
    url, headers = hosts_playoff_url(bracket), bracket.account.headers
    preview = json_object(await client.get(url, headers=headers))
    seeding = {side: preview[side] for side in ("winners", "losers")}
    checked = json_object(await client.post(f"{url}/check", json=seeding, headers=headers))
    assert checked == {"rematches": preview["rematches"]}
    json_object(await client.post(url, json=seeding, headers=headers))
