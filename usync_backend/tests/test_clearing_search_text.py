import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import httpx
import pytest

from app.core.db import AsyncSessionLocal
from app.models.host_data import Events
from tests.support.accounts import Account, create_account, create_staff, make_staff
from tests.support.address_search import change_address, next_lookup_in, reference_to
from tests.support.converting import listed_tournament
from tests.support.event_drafts import HOSTED_LAN, LISTED_LAN, published
from tests.support.event_images import uploaded_to_event
from tests.support.fake_nominatim import (
    CONVENTION_CENTER_ADDRESS,
    WRIGLEY_FIELD,
    FakeNominatim,
)
from tests.support.fake_supabase import FakeSupabase
from tests.support.hosted_events import HostedEvent, add_event_admin, hosted_events, posted
from tests.support.information_pages import LAN_PAGE, TOURNAMENT_PAGE
from tests.support.listed_brackets import create_bracket
from tests.support.listings import AUTUMN_LEAGUE_PAGE, autumn_league
from tests.support.passes import add_tier, create_lan
from tests.support.responses import json_object
from tests.support.staff_listings import BY_HAND, edit_listing
from tests.support.whole_events import EASTERN

# Text uSync staff wrote for search results names the event, its day and its place, so it goes once
# whoever runs the event changes one of those. What's built instead is in test_seo_text.

WRITTEN = ("The Friday Cup", "Ohio's biggest event.")
NEW_ADDRESS = "1060 W Addison St"


async def write_search_text(event_id: object) -> None:
    async with AsyncSessionLocal.begin() as db:
        event = await db.get_one(Events, event_id)
        event.seo_title, event.seo_description = WRITTEN


async def search_text(client: httpx.AsyncClient, page_url: str) -> tuple[str, str]:
    page = json_object(await client.get(page_url))
    return page["seo_title"], page["seo_description"]


async def reference_to_new_address(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, account: Account
) -> str:
    fake_nominatim.places[NEW_ADDRESS] = [WRIGLEY_FIELD]
    reference = await reference_to(client, account, NEW_ADDRESS)
    await next_lookup_in(timedelta(0))
    return reference


@pytest.fixture
async def host() -> Account:
    return await create_account("host")


# ---- listed events -----------------------------------------------------------------------


@pytest.fixture
async def tournament(client: httpx.AsyncClient, host: Account) -> str:
    event_id = await listed_tournament(client, host, endDate="2030-01-05", timezone=EASTERN)
    await write_search_text(event_id)
    return event_id


@pytest.mark.parametrize(
    ("changes", "built"),
    [
        (
            {"name": "Saturday Cup"},
            (
                "Saturday Cup - Call of Duty",
                "3v3 Call of Duty tournament, January 4 - 5, 2030.",
            ),
        ),
        (
            {"startsAt": "2030-01-05T20:00:00Z"},
            ("Friday Cup - Call of Duty", "3v3 Call of Duty tournament, January 5, 2030."),
        ),
        (
            {"endDate": "2030-01-06"},
            ("Friday Cup - Call of Duty", "3v3 Call of Duty tournament, January 4 - 6, 2030."),
        ),
        (
            {"endDate": None},
            ("Friday Cup - Call of Duty", "3v3 Call of Duty tournament, January 4, 2030."),
        ),
    ],
    ids=["name", "start", "last day", "no last day"],
)
async def test_an_owner_changing_what_or_when_their_event_is_clears_its_search_text(
    client: httpx.AsyncClient,
    host: Account,
    tournament: str,
    changes: dict[str, Any],
    built: tuple[str, str],
):
    json_object(await edit_listing(client, host, tournament, **changes))

    assert await search_text(client, TOURNAMENT_PAGE) == built


@pytest.mark.parametrize(
    "changes",
    [
        {
            "name": " Friday Cup ",
            "game": "call_of_duty",
            "startsAt": "2030-01-04T22:00:00-05:00",
            "endDate": "2030-01-05",
        },
        {"description": "Bring a friend."},
        {"entryFeeCents": 500, "prizeCents": 100_000, "prizeBasis": "guaranteed"},
        {"teamSize": "4v4", "bestOf": 3, "externalUrl": "https://example.gg/cup"},
    ],
    ids=["what it already has", "description", "fee and prize", "other settings"],
)
async def test_any_other_change_by_an_owner_keeps_the_search_text(
    client: httpx.AsyncClient, host: Account, tournament: str, changes: dict[str, Any]
):
    json_object(await edit_listing(client, host, tournament, **changes))

    assert await search_text(client, TOURNAMENT_PAGE) == WRITTEN


async def test_a_new_image_keeps_the_search_text(
    client: httpx.AsyncClient, storage: FakeSupabase, host: Account, tournament: str
):
    await uploaded_to_event(client, host, tournament, "header")

    assert await search_text(client, TOURNAMENT_PAGE) == WRITTEN


@pytest.mark.parametrize("owns_it", [False, True], ids=["another's", "their own"])
async def test_staff_editing_a_listed_event_keep_its_search_text(
    client: httpx.AsyncClient, host: Account, tournament: str, owns_it: bool
):
    staff = host if owns_it else await create_staff()
    if owns_it:
        await make_staff(host)

    json_object(
        await edit_listing(
            client,
            staff,
            tournament,
            name="Saturday Cup",
            startsAt="2030-01-05T20:00:00Z",
            endDate="2030-01-06",
        )
    )

    assert await search_text(client, TOURNAMENT_PAGE) == WRITTEN


async def test_an_owner_changing_their_leagues_game_or_dates_clears_its_search_text(
    client: httpx.AsyncClient, host: Account
):
    league = await autumn_league(owner=host, seasonality=None, fee_details=["Team Fee: $100"])
    changes: list[tuple[dict[str, Any], str, tuple[str, str]]] = [
        (
            {"startDate": "2030-01-05", "endDate": "2030-03-30", "timezone": EASTERN},
            AUTUMN_LEAGUE_PAGE,
            ("Autumn League - Halo", "4v4 Halo league, January 5 - March 30, 2030."),
        ),
        (
            {"game": "call_of_duty"},
            AUTUMN_LEAGUE_PAGE.replace("Halo", "Call%20of%20Duty"),
            (
                "Autumn League - Call of Duty",
                "4v4 Call of Duty league, January 5 - March 30, 2030.",
            ),
        ),
    ]
    for sent, page_url, built in changes:
        await write_search_text(league)
        json_object(await edit_listing(client, host, league, **sent))
        assert await search_text(client, page_url) == built


async def test_a_leagues_new_timezone_keeps_its_first_day_and_its_search_text(
    client: httpx.AsyncClient, host: Account
):
    league = await autumn_league(owner=host, seasonality=None, fee_details=["Team Fee: $100"])
    dates = {"startDate": "2030-01-05", "endDate": "2030-03-30"}
    json_object(await edit_listing(client, host, league, timezone=EASTERN, **dates))
    await write_search_text(league)

    json_object(await edit_listing(client, host, league, timezone="America/Chicago"))

    assert await search_text(client, AUTUMN_LEAGUE_PAGE) == WRITTEN


# ---- a listed LAN's place ----------------------------------------------------------------

IN_CHICAGO = (
    "Friday Cup - Halo",
    "4v4 Halo LAN in Chicago, IL, January 4 - 6, 2030.",
)


@pytest.fixture
async def lan(client: httpx.AsyncClient, host: Account) -> str:
    event_id = await published(client, host, LISTED_LAN)
    await write_search_text(event_id)
    return event_id


async def test_an_owner_moving_their_lan_with_an_edit_clears_its_search_text(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, host: Account, lan: str
):
    reference = await reference_to_new_address(client, fake_nominatim, host)

    json_object(await edit_listing(client, host, lan, address=NEW_ADDRESS, reference=reference))

    assert await search_text(client, LAN_PAGE) == IN_CHICAGO


async def test_an_owner_moving_their_lan_by_hand_clears_its_search_text(
    client: httpx.AsyncClient, host: Account, lan: str
):
    by_hand = BY_HAND | {"address": "1 Main St", "city": "Dayton"}

    json_object(await edit_listing(client, host, lan, **by_hand))

    assert await search_text(client, LAN_PAGE) == (
        "Friday Cup - Halo",
        "4v4 Halo LAN in Dayton, OH, January 4 - 6, 2030.",
    )


async def test_an_owner_changing_only_their_lans_address_clears_its_search_text(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, host: Account, lan: str
):
    reference = await reference_to_new_address(client, fake_nominatim, host)

    json_object(await change_address(client, host, lan, NEW_ADDRESS, reference))

    assert await search_text(client, LAN_PAGE) == IN_CHICAGO


async def test_picking_the_address_a_lan_already_has_keeps_its_search_text(
    client: httpx.AsyncClient, host: Account, lan: str
):
    reference = await reference_to(client, host, CONVENTION_CENTER_ADDRESS)

    json_object(await change_address(client, host, lan, CONVENTION_CENTER_ADDRESS, reference))

    assert await search_text(client, LAN_PAGE) == WRITTEN


async def test_staff_moving_a_lan_keep_its_search_text(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, lan: str
):
    staff = await create_staff()
    reference = await reference_to_new_address(client, fake_nominatim, staff)

    json_object(await change_address(client, staff, lan, NEW_ADDRESS, reference))

    assert await search_text(client, LAN_PAGE) == WRITTEN


# ---- hosted events -----------------------------------------------------------------------


@dataclass(frozen=True)
class HostedLan:
    public_id: str
    owner: Account
    event_admin: Account
    staff: Account

    def account(self, who: str) -> Account:
        return {"owner": self.owner, "event admin": self.event_admin, "staff": self.staff}[who]


@pytest.fixture
async def hosted_lan(client: httpx.AsyncClient, host: Account) -> HostedLan:
    event_id = await published(client, host, HOSTED_LAN)
    [event] = await hosted_events(client, host)
    admin = await add_event_admin(
        client,
        HostedEvent(
            id=uuid.UUID(event_id),
            public_id=event["id"],
            name="Friday Cup",
            host=host,
            team_size=4,
            entry_fee_cents=0,
        ),
    )
    await write_search_text(event_id)
    return HostedLan(event["id"], host, admin, await create_staff())


async def edit_hosted(
    client: httpx.AsyncClient, public_id: str, account: Account, **changes: Any
) -> None:
    json_object(await client.patch(f"/brackets/{public_id}", json=changes, headers=account.headers))


async def delay(
    client: httpx.AsyncClient, public_id: str, account: Account, starts_at: str
) -> None:
    json_object(
        await client.post(
            f"/brackets/{public_id}/delays",
            json={"startsAt": starts_at},
            headers=account.headers,
        )
    )


RUNNING_IT = pytest.mark.parametrize("who", ["owner", "event admin"])


@RUNNING_IT
async def test_renaming_a_hosted_event_clears_its_search_text(
    client: httpx.AsyncClient, hosted_lan: HostedLan, who: str
):
    await edit_hosted(client, hosted_lan.public_id, hosted_lan.account(who), name="Saturday Cup")

    assert await search_text(client, LAN_PAGE) == (
        "Saturday Cup - Halo",
        "4v4 Halo LAN in Columbus, OH, January 1, 2030.",
    )


@RUNNING_IT
async def test_delaying_a_hosted_event_clears_its_search_text(
    client: httpx.AsyncClient, hosted_lan: HostedLan, who: str
):
    await delay(client, hosted_lan.public_id, hosted_lan.account(who), "2030-01-02T18:00:00Z")

    assert await search_text(client, LAN_PAGE) == (
        "Friday Cup - Halo",
        "4v4 Halo LAN in Columbus, OH, January 2, 2030.",
    )


@RUNNING_IT
async def test_moving_a_hosted_lan_clears_its_search_text(
    client: httpx.AsyncClient,
    fake_nominatim: FakeNominatim,
    hosted_lan: HostedLan,
    who: str,
):
    account = hosted_lan.account(who)
    reference = await reference_to_new_address(client, fake_nominatim, account)

    json_object(await change_address(client, account, hosted_lan.public_id, NEW_ADDRESS, reference))

    assert await search_text(client, LAN_PAGE) == (
        "Friday Cup - Halo",
        "4v4 Halo LAN in Chicago, IL, January 1, 2030.",
    )


async def test_changing_a_hosted_lans_text_only_place_clears_its_search_text(
    client: httpx.AsyncClient, host: Account
):
    public_id = await posted(
        client, host, name="Friday Cup", eventType="lan", venue="The old arcade"
    )
    await write_search_text(json_object(await client.get(LAN_PAGE))["event_id"])

    await edit_hosted(client, public_id, host, venue="The new arcade")

    assert await search_text(client, LAN_PAGE) == (
        "Friday Cup - Call of Duty",
        "4v4 Call of Duty LAN in The new arcade, January 1, 2030.",
    )


async def test_other_changes_to_a_hosted_event_keep_its_search_text(
    client: httpx.AsyncClient, storage: FakeSupabase, host: Account, hosted_lan: HostedLan
):
    await edit_hosted(
        client, hosted_lan.public_id, host, name="Friday Cup", description="Bring a pad.", bestOf=5
    )
    await delay(client, hosted_lan.public_id, host, "2030-01-01T18:00:00Z")
    await uploaded_to_event(client, host, hosted_lan.public_id, "banner")

    assert await search_text(client, LAN_PAGE) == WRITTEN


async def test_staff_changing_a_hosted_event_keep_its_search_text(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim, hosted_lan: HostedLan
):
    staff = hosted_lan.staff
    reference = await reference_to_new_address(client, fake_nominatim, staff)

    await edit_hosted(client, hosted_lan.public_id, staff, name="Saturday Cup")
    await delay(client, hosted_lan.public_id, staff, "2030-01-02T18:00:00Z")
    json_object(await change_address(client, staff, hosted_lan.public_id, NEW_ADDRESS, reference))

    assert await search_text(client, LAN_PAGE) == WRITTEN


async def test_an_owner_delaying_the_bracket_of_their_listed_lan_clears_its_search_text(
    client: httpx.AsyncClient, host: Account
):
    lan = await create_lan(
        name="Friday Cup",
        path="/friday-cup",
        location="Columbus, OH",
        owner=host,
        last_day=date(2030, 1, 3),
    )
    await add_tier(lan, requires_team=True, team_size=2)
    created = json_object(await create_bracket(client, await create_staff(), lan), 201)
    await write_search_text(lan.event_id)

    await delay(client, created["public_id"], host, "2030-01-02T18:00:00Z")

    assert await search_text(client, LAN_PAGE) == (
        "Friday Cup - Halo",
        "2v2 Halo LAN in Columbus, OH, January 2 - 3, 2030.",
    )
