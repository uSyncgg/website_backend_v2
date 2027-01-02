import uuid

import httpx

from tests.support.accounts import add_player_profile, create_account, create_staff
from tests.support.converting import conversion_form, convert, listed_tournament
from tests.support.event_claims import claim_page, file_claim
from tests.support.fake_resend import FakeResend
from tests.support.fake_supabase import FakeSupabase
from tests.support.responses import assert_refused, json_object
from tests.support.staff_listings import STAFF_TOURNAMENT, post_listing
from tests.support.whole_events import DAY, staff_cancel, start_in

# Listed tournaments nobody owns, which a host can claim like the other kinds of listings.


async def ownerless_tournament(client: httpx.AsyncClient) -> str:
    """As uSync staff post one. It's called Friday Cup."""

    posted = await post_listing(client, await create_staff(), STAFF_TOURNAMENT)
    return str(json_object(posted, 201)["id"])


async def test_a_past_tournament_left_by_a_deleted_account_can_be_claimed(
    client: httpx.AsyncClient, storage: FakeSupabase, fake_resend: FakeResend
):
    first_host, host = await create_account("host"), await create_account("host")
    await add_player_profile(first_host)
    event_id = await listed_tournament(client, first_host, name="Friday Cup")
    await start_in(event_id, -400 * DAY)
    left = await client.delete("/users/me", headers=first_host.headers)
    assert left.status_code == 204, left.text

    page = json_object(await client.get("/events/tournaments/friday-cup/information"))
    assert (page["event_id"], page["has_owner"]) == (event_id, False)
    assert await claim_page(client, page["event_id"], host) == {
        "event_id": event_id,
        "name": "Friday Cup",
        "event_type": "tournament",
        "kind": "tournament",
        "owned": False,
        "pending_claim": False,
        "cancelled": False,
        "last_refusal": None,
    }

    claim = json_object(await file_claim(client, event_id, host), 201)

    assert (claim["event_id"], claim["status"]) == (event_id, "pending")
    assert (await claim_page(client, event_id, host))["pending_claim"] is True
    assert [email["subject"] for email in fake_resend.emails] == ["New event claim: Friday Cup"]
    assert_refused(
        await file_claim(client, event_id, host),
        409,
        "You already have a claim for this event under review.",
    )


async def test_an_upcoming_tournament_staff_posted_can_be_claimed(
    client: httpx.AsyncClient, storage: FakeSupabase, fake_resend: FakeResend
):
    event_id, host = await ownerless_tournament(client), await create_account("host")

    assert (await claim_page(client, event_id, host))["owned"] is False
    json_object(await file_claim(client, event_id, host), 201)


async def test_a_tournament_with_an_owner_says_so(client: httpx.AsyncClient):
    event_id = await listed_tournament(client, await create_account("host"))
    other_host = await create_account("host")

    assert (await claim_page(client, event_id, other_host))["owned"] is True
    assert_refused(
        await file_claim(client, event_id, other_host),
        409,
        "This event already has an owner on uSync.",
    )


async def test_a_cancelled_tournament_cant_be_claimed(client: httpx.AsyncClient):
    event_id = await ownerless_tournament(client)
    json_object(await staff_cancel(client, event_id, await create_staff()))

    assert_refused(
        await file_claim(client, event_id, await create_account("host")),
        409,
        "This event was cancelled, so it can't be claimed.",
    )


async def test_a_hosted_tournament_cant_be_claimed(client: httpx.AsyncClient):
    owner, other_host = await create_account("host"), await create_account("host")
    event_id = await listed_tournament(client, owner)
    json_object(await convert(client, event_id, owner, conversion_form(owner)))

    page = await client.get(f"/host/event-claims/events/{event_id}", headers=other_host.headers)

    for refused in (page, await file_claim(client, event_id, other_host)):
        assert_refused(refused, 404, "This event could not be found.")


async def test_an_id_nothing_has_cant_be_claimed(client: httpx.AsyncClient):
    assert_refused(
        await file_claim(client, uuid.uuid4(), await create_account("host")),
        404,
        "This event could not be found.",
    )
