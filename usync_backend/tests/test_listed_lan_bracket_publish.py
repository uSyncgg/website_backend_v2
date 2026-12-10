from dataclasses import dataclass
from typing import Any

import httpx

from app.models.event_registration import PassPlayer
from tests.support.accounts import Account, create_staff
from tests.support.fake_stripe import FakeStripe
from tests.support.hosted_events import add_entry, create_event, create_team
from tests.support.listed_brackets import create_bracket, create_usync_host
from tests.support.passes import Lan, Pass, add_tier, buy_pass, create_lan


@dataclass(frozen=True)
class ListedBracket:
    staff: Account
    lan: Lan
    team_pass: Pass
    public_id: str


async def listed_bracket(client: httpx.AsyncClient) -> ListedBracket:
    """A listed LAN with a 2-player competitor tier, whose bracket staff have created."""

    staff = await create_staff(can_manage_money=False)
    await create_usync_host()
    lan = await create_lan(name="Basai Crown Series")
    team_pass = await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=2)
    created = await create_bracket(client, staff, lan)
    assert created.status_code == 201, created.text
    return ListedBracket(staff, lan, team_pass, created.json()["public_id"])


def players(*gamertags: str) -> list[PassPlayer]:
    return [{"gamertag": gamertag, "socials": {}} for gamertag in gamertags]


async def bracket_page(
    client: httpx.AsyncClient, public_id: str, account: Account | None = None
) -> dict[str, Any]:
    """GET /brackets/{public_id}: the public page, or the seeding page when staff load it."""

    response = await client.get(
        f"/brackets/{public_id}", headers=account.headers if account else None
    )
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    return page


async def seeded(
    client: httpx.AsyncClient, fake_stripe: FakeStripe, bracket: ListedBracket, *teams: str
) -> list[str]:
    """Buys a pass for each team, then staff save a draft seeding them in reverse order."""

    for team in teams:
        await buy_pass(client, fake_stripe, bracket.team_pass, team_name=team)
    page = await bracket_page(client, bracket.public_id, bracket.staff)
    seeds = [entrant["id"] for entrant in reversed(page["entrants"])]
    saved = await client.put(
        f"/brackets/{bracket.public_id}/bracket",
        json={"seeds": seeds},
        headers=bracket.staff.headers,
    )
    assert saved.status_code == 200, saved.text
    return seeds


async def publish(client: httpx.AsyncClient, bracket: ListedBracket) -> httpx.Response:
    return await client.post(
        f"/brackets/{bracket.public_id}/bracket/publish", headers=bracket.staff.headers
    )


async def test_publish_uses_the_saved_seeds_and_keeps_every_entrant(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    seeds = await seeded(client, fake_stripe, bracket, "Alpha", "Bravo", "Charlie", "Delta")

    published = await publish(client, bracket)

    assert published.status_code == 200, published.text
    page = await bracket_page(client, bracket.public_id)
    assert page["bracket"]["status"] == "published"
    assert page["bracket"]["seeds"] == seeds
    assert sorted(entrant["name"] for entrant in page["entrants"]) == [
        "Alpha",
        "Bravo",
        "Charlie",
        "Delta",
    ]
    first_round = [(match["a"], match["b"]) for match in page["bracket"]["built"]["rounds"][0]]
    assert first_round == [(seeds[0], seeds[3]), (seeds[1], seeds[2])]


async def test_publish_opens_no_match_chats(client: httpx.AsyncClient, fake_stripe: FakeStripe):
    bracket = await listed_bracket(client)
    await seeded(client, fake_stripe, bracket, "Alpha", "Bravo", "Charlie", "Delta")

    published = await publish(client, bracket)

    assert published.status_code == 200, published.text
    matches = published.json()["bracket"]["matches"]
    assert [(code, match["chatId"]) for code, match in matches.items()] == [
        ("r0m0", None),
        ("r0m1", None),
    ]


async def test_publish_reconciles_entrants_first_and_sends_a_changed_field_back_for_review(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    seeds = await seeded(client, fake_stripe, bracket, "Alpha", "Bravo")
    await buy_pass(client, fake_stripe, bracket.team_pass, team_name="Charlie")

    refused = await publish(client, bracket)

    assert refused.status_code == 409, refused.text
    page = await bracket_page(client, bracket.public_id, bracket.staff)
    assert page["bracket"]["status"] == "draft"
    assert page["bracket"]["seeds"][:2] == seeds
    assert len(page["bracket"]["seeds"]) == 3
    assert (await publish(client, bracket)).status_code == 200


async def test_hosted_publish_still_drops_short_entries_and_opens_match_chats(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=2)
    full = [await add_entry(event, await create_team(players=2)) for _ in range(2)]
    short = await add_entry(event, await create_team(players=1))
    host = event.host.headers
    url = f"/brackets/{event.public_id}/bracket"
    seeds = [str(entry.id) for entry in (*full, short)]
    assert (await client.put(url, json={"seeds": seeds}, headers=host)).status_code == 200

    published = await client.post(f"{url}/publish", headers=host)

    assert published.status_code == 200, published.text
    page = published.json()
    assert [entrant["id"] for entrant in page["entrants"]] == seeds[:2]
    assert page["bracket"]["matches"]["r0m0"]["chatId"] is not None


async def test_the_public_bracket_shows_entrants_names_and_gamertags_only_without_logging_in(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    private = {
        "email": "buyer@example.com",
        "name": "BuyerUsername",
        "org_twitter": "@BuyerOrg",
        "answers": {"Discord": "buyer#1234"},
    }
    order = await buy_pass(
        client,
        fake_stripe,
        bracket.team_pass,
        team_name="Alpha",
        players=[
            {"gamertag": "Ace", "socials": {"twitter": "@AceSocial"}},
            {"gamertag": "Bolt", "socials": {}},
        ],
        **private,
    )
    await seeded(client, fake_stripe, bracket, "Bravo")
    assert (await publish(client, bracket)).status_code == 200

    response = await client.get(f"/brackets/{bracket.public_id}")

    assert response.status_code == 200, response.text
    page = response.json()
    assert page["listedLan"] is True
    assert page["registrationOpen"] is False
    alpha = next(entrant for entrant in page["entrants"] if entrant["name"] == "Alpha")
    assert {key: value for key, value in alpha.items() if key not in ("id", "registeredAt")} == {
        "name": "Alpha",
        "gamertags": ["Ace", "Bolt"],
        "captain": "",
        "status": "signed_up",
        "teamId": None,
        "teamName": None,
        "players": [],
        "roster": [],
        "rosterSize": 0,
        "payMode": None,
        "paidPlayers": [],
        "email": None,
        "answers": None,
        "pass": None,
    }
    for secret in ("buyer@example.com", "BuyerUsername", "@BuyerOrg", "buyer#1234", "@AceSocial"):
        assert secret not in response.text
    assert order.payment_intent["id"] not in response.text
    assert all(not match["canAct"] for match in page["bracket"]["matches"].values())


async def test_a_hosted_event_is_not_a_listed_lan_bracket(client: httpx.AsyncClient):
    event = await create_event()

    page = await bracket_page(client, event.public_id)

    assert page["listedLan"] is False


async def lan_page_bracket(client: httpx.AsyncClient, lan: Lan) -> httpx.Response:
    """What the listed LAN's own page asks, logged out, to show "View bracket"."""

    return await client.get(f"/events/lans/{lan.slug}/bracket")


async def test_the_listed_lan_page_gets_its_bracket_only_once_published(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    bracket = await listed_bracket(client)
    await seeded(client, fake_stripe, bracket, "Alpha", "Bravo")
    draft = await lan_page_bracket(client, bracket.lan)

    assert (await publish(client, bracket)).status_code == 200
    published = await lan_page_bracket(client, bracket.lan)

    assert (draft.status_code, draft.json()) == (200, None)
    assert (published.status_code, published.json()) == (
        200,
        {"public_id": bracket.public_id, "status": "published"},
    )


async def test_a_listed_lan_without_a_bracket_has_none_on_its_page(client: httpx.AsyncClient):
    lan = await create_lan()

    response = await lan_page_bracket(client, lan)

    assert (response.status_code, response.json()) == (200, None)


async def test_an_unknown_listed_lan_has_no_page_bracket(client: httpx.AsyncClient):
    response = await client.get("/events/lans/no-such-lan/bracket")

    assert response.status_code == 404
