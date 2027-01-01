from dataclasses import dataclass
from typing import Any

import httpx

from tests.support.accounts import Account, create_staff
from tests.support.hosted_events import EventWithBracket, event_page
from tests.support.passes import Lan, add_tier, create_lan
from tests.support.responses import json_object


@dataclass(frozen=True)
class ListedBracket:
    public_id: str
    staff: Account
    # The entrants' ids, in the order they were added.
    seeds: list[str]


def bracket_settings(**settings: Any) -> dict[str, Any]:
    """Single elimination, best of 3, unless overridden."""

    return {
        "format": "single_elim",
        "best_of": 3,
        "final_best_of": None,
        "starts_at": "2030-01-01T18:00:00Z",
    } | settings


async def create_bracket(
    client: httpx.AsyncClient, staff: Account, lan: Lan, **settings: Any
) -> httpx.Response:
    """Staff create the listed LAN's bracket, with bracket_settings."""

    return await client.post(
        f"/admin/passes/events/{lan.event_id}/bracket",
        json=bracket_settings(**settings),
        headers=staff.headers,
    )


async def create_own_bracket(
    client: httpx.AsyncClient, account: Account, lan: Lan, **settings: Any
) -> httpx.Response:
    """create_bracket, as the listed LAN's owner does it."""

    return await client.post(
        f"/events/{lan.event_id}/bracket",
        json=bracket_settings(**settings),
        headers=account.headers,
    )


async def add_listed_entrant(
    client: httpx.AsyncClient, staff: Account, lan: Lan, name: str
) -> dict[str, Any]:
    """Staff add an entrant with no gamertags to the listed LAN's bracket. Returns the bracket."""

    added = await client.post(
        f"/admin/passes/events/{lan.event_id}/bracket/entrants",
        json={"name": name, "gamertags": []},
        headers=staff.headers,
    )
    return json_object(added, 201)


async def list_entrants(client: httpx.AsyncClient, staff: Account, lan: Lan) -> httpx.Response:
    """Staff load the entrant list of the listed LAN's bracket, which reconciles it first."""

    return await client.get(
        f"/admin/passes/events/{lan.event_id}/bracket/entrants", headers=staff.headers
    )


async def listed_bracket(
    client: httpx.AsyncClient, format_: str, entrant_count: int
) -> ListedBracket:
    """A listed LAN's bracket (the only kind every Format is open to), ready to be seeded."""

    staff = await create_staff(can_manage_money=False)
    lan = await create_lan()
    await add_tier(lan, tier_name="Team Pass", requires_team=True, team_size=2)
    groups = {"group_count": 2, "group_best_of": 3} if format_ == "groups_double_elim" else {}
    public_id = json_object(
        await create_bracket(client, staff, lan, format=format_, **groups), 201
    )["public_id"]
    names = [f"Team {number}" for number in range(1, entrant_count + 1)]
    for name in names:
        await add_listed_entrant(client, staff, lan, name)
    page = await event_page(client, public_id, staff)
    ids = {entrant["name"]: entrant["id"] for entrant in page["entrants"]}
    return ListedBracket(public_id, staff, [ids[name] for name in names])


def lan_entrants_url(event: EventWithBracket) -> str:
    """Where whoever runs a listed LAN's bracket manages its entrants."""

    return f"/brackets/{event.public_id}/lan-entrants"


def hosts_playoff_url(event: EventWithBracket) -> str:
    return f"/brackets/{event.public_id}/bracket/playoff"


def playoff_url(event: EventWithBracket) -> str:
    return f"/admin/events/{event.public_id}/bracket/playoff"


async def proposed_playoff(
    client: httpx.AsyncClient, event: EventWithBracket, manager: Account
) -> dict[str, list[str]]:
    """The playoff seeding the server proposes once the groups are played."""

    preview = json_object(await client.get(playoff_url(event), headers=manager.headers))
    return {side: preview[side] for side in ("winners", "losers")}


async def build_playoff(
    client: httpx.AsyncClient,
    event: EventWithBracket,
    seeding: dict[str, list[str]],
    manager: Account,
) -> dict[str, Any]:
    """The manager builds the playoff bracket. Returns the event page."""

    return json_object(await client.post(playoff_url(event), json=seeding, headers=manager.headers))
