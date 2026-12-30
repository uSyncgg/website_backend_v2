import asyncio
from datetime import datetime
from typing import Any

import httpx
import pytest

from app.services import event_limit
from tests.support.accounts import Account, add_player_profile, create_account
from tests.support.event_drafts import (
    draft_ids,
    pick_first_match,
    publish_draft,
    save,
    saved_form,
    start_draft,
    start_outdated_draft,
)
from tests.support.fake_nominatim import CONVENTION_CENTER_ADDRESS
from tests.support.fake_openai import FakeOpenAI
from tests.support.hosted_events import (
    FROZEN,
    GUARANTEED,
    admin_invites,
    event_page,
    hosted_events,
    post_event,
    posted,
)
from tests.support.money import fund_wallet
from tests.support.responses import assert_refused, assert_refused_for, json_object
from tests.support.tournaments import with_game
from tests.support.wallets import WalletBalances, freeze_wallet, wallet_balances

# A host publishing a Draft Event that uSync will host.

PASSED = "This start time has already passed. Pick a later one."
ENTRY_FUNDED = {"prizeFunding": "entry_funded", "payoutStructure": [10_000]}


def hosted_form(host: Account, **fields: Any) -> dict[str, Any]:
    """A free tournament ready to publish, unless told otherwise."""

    return {
        "hosting": "hosted",
        "hostProfile": host.profile_public_id,
        "name": "Friday Cup",
        "eventType": "tournament",
        "format": "single_elim",
        "teamSize": "4v4",
        "bestOf": 3,
        "startsAt": "2030-01-01T18:00:00Z",
        "entryFeeCents": 0,
    } | with_game(fields)


async def test_a_hosted_draft_isnt_published_free_unless_its_host_says_so(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    draft_id = await start_draft(client, host, **hosted_form(host, entryFeeCents=None))

    refused = await publish_draft(client, host, draft_id)

    assert_refused_for(
        refused, {"entryFeeCents": "Add the entry fee per player, or 0 if it's free."}
    )
    assert await hosted_events(client, host) == []


async def test_a_hosted_draft_that_sells_passes_needs_no_entry_fee(client: httpx.AsyncClient):
    host = await create_account("host")
    passes = {"enabled": True, "tiers": [{"name": "Team Pass", "price": "$100"}]}
    form = hosted_form(host, entryFeeCents=None, payments=passes)
    draft_id = await start_draft(client, host, **form)

    json_object(await publish_draft(client, host, draft_id))


async def test_a_published_hosted_draft_becomes_an_event_taking_registrations(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    draft_id = await start_draft(client, host, **hosted_form(host, description="Bring a pad."))

    published = json_object(await publish_draft(client, host, draft_id))

    [event] = await hosted_events(client, host)
    assert published == {
        "id": draft_id,
        "hosting": "hosted",
        "path": "/friday-cup",
        "bracketPublicId": event["id"],
    }
    page = await event_page(client, published["bracketPublicId"])
    assert (page["name"], page["description"], page["stage"], page["startsAt"]) == (
        "Friday Cup",
        "Bring a pad.",
        "registration",
        "2030-01-01T18:00:00+00:00",
    )
    assert await draft_ids(client, host) == []
    assert_refused(await publish_draft(client, host, draft_id), 404, "Draft event not found.")


async def test_publishing_twice_at_once_makes_one_event(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_draft(client, host, **hosted_form(host))

    tabs = await asyncio.gather(*(publish_draft(client, host, draft_id) for _ in range(2)))

    assert sorted(tab.status_code for tab in tabs) == [200, 404]
    assert len(await hosted_events(client, host)) == 1


async def test_another_account_cant_publish_a_draft(client: httpx.AsyncClient):
    host, other = await create_account("host"), await create_account("host")
    draft_id = await start_draft(client, host, **hosted_form(host))

    assert_refused(await publish_draft(client, other, draft_id), 404, "Draft event not found.")

    assert await draft_ids(client, host) == [draft_id]


async def test_publishing_takes_the_guarantee_from_the_hosts_wallet(client: httpx.AsyncClient):
    host = await create_account("host")
    await fund_wallet(host, deposited_cents=15_000)
    draft_id = await start_draft(client, host, **hosted_form(host, **GUARANTEED))
    assert await wallet_balances(client, host) == WalletBalances(deposited=15_000)

    json_object(await publish_draft(client, host, draft_id))

    assert await wallet_balances(client, host) == WalletBalances(deposited=5_000)


async def test_a_wallet_short_of_the_guarantee_leaves_the_draft_and_wallet_alone(
    client: httpx.AsyncClient,
):
    host, admin = await create_account("host"), await create_account()
    await fund_wallet(host, deposited_cents=9_999)
    draft_id = await start_draft(
        client, host, **hosted_form(host, admins=[admin.profile_public_id], **GUARANTEED)
    )
    saved = await saved_form(client, host, draft_id)

    refused = await publish_draft(client, host, draft_id)

    assert_refused(
        refused,
        409,
        "Sign-ups open once your $100.00 guaranteed prize is paid in, and your wallet doesn't "
        "have enough. Add funds, then open sign-ups.",
    )
    assert await saved_form(client, host, draft_id) == saved
    assert await wallet_balances(client, host) == WalletBalances(deposited=9_999)
    assert await hosted_events(client, host) == []
    assert await admin_invites(client, admin) == []
    await fund_wallet(host, deposited_cents=1)
    json_object(await publish_draft(client, host, draft_id))


async def test_a_frozen_wallet_leaves_the_draft_and_wallet_alone(client: httpx.AsyncClient):
    host = await create_account("host")
    await fund_wallet(host, deposited_cents=15_000)
    await freeze_wallet(host)
    draft_id = await start_draft(client, host, **hosted_form(host, **GUARANTEED))
    saved = await saved_form(client, host, draft_id)

    refused = await publish_draft(client, host, draft_id)

    assert_refused(refused, 409, FROZEN)
    assert await saved_form(client, host, draft_id) == saved
    assert await wallet_balances(client, host) == WalletBalances(deposited=15_000)
    assert await hosted_events(client, host) == []


async def test_a_frozen_wallet_cant_open_registration_for_a_guaranteed_event(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    await fund_wallet(host, deposited_cents=15_000)
    await freeze_wallet(host)
    public_id = await posted(client, host, registrationOpen=False, **GUARANTEED)

    refused = await client.patch(
        f"/brackets/{public_id}", json={"registrationOpen": True}, headers=host.headers
    )

    assert_refused(refused, 409, FROZEN)


async def test_picked_admins_are_invited_only_once_the_draft_is_published(
    client: httpx.AsyncClient,
):
    host, admin = await create_account("host"), await create_account()
    # Picked twice, but invited once.
    picks = [admin.profile_public_id] * 2
    draft_id = await start_draft(client, host, **hosted_form(host, admins=picks))
    assert await admin_invites(client, admin) == []

    json_object(await publish_draft(client, host, draft_id))

    [invite] = await admin_invites(client, admin)
    assert invite["eventName"] == "Friday Cup"


async def test_each_admin_who_cant_be_invited_is_reported_on_their_own(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
):
    host, fine = await create_account("host"), await create_account()
    own_player, other_host = await add_player_profile(host), await create_account("host")
    picks = [profile.profile_public_id for profile in (own_player, fine, other_host)] + ["nobody"]
    draft_id = await start_draft(client, host, **hosted_form(host, admins=picks, bestOf=2))
    expected = {
        "bestOf": "Best of has to be odd.",
        f"admins.{own_player.profile_public_id}": "You already run this event.",
        f"admins.{other_host.profile_public_id}": "Player not found.",
        "admins.nobody": "Player not found.",
    }

    assert_refused_for(await publish_draft(client, host, draft_id), expected)
    assert_refused_for(await post_event(client, host, admins=picks, bestOf=2), expected)

    assert fake_openai.moderation_calls == 0
    assert await admin_invites(client, fine) == []


NO_LONGER_ACCEPTED = "The saved {} isn't accepted any more. Enter it again."


async def test_an_almost_empty_hosted_draft_is_refused_for_everything_missing(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    draft_id = await start_draft(client, host, hosting="hosted", finalBestOf=2, entryFeeCents=500)

    refused = await publish_draft(client, host, draft_id)

    assert_refused_for(
        refused,
        {
            "hostProfile": "Pick a host profile to post this event from.",
            "eventType": "Pick what type of event this is.",
            "name": "Give the event a name.",
            "startsAt": "Add when the event starts.",
            "game": "Pick one of the supported games.",
            "format": "Pick one of the bracket formats offered.",
            "teamSize": "Pick a team size.",
            "bestOf": "Pick a best of.",
            "finalBestOf": "Finals need an odd best of.",
            "prizeFunding": "Choose how the prize is paid: guaranteed by you, or from the entry "
            "fees.",
        },
    )
    assert await draft_ids(client, host) == [draft_id]


async def test_a_draft_without_a_kind_still_hears_what_every_event_needs(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    draft_id = await start_draft(client, host, name=" ", startsAt="2020-01-01T18:00:00Z")

    refused = await publish_draft(client, host, draft_id)

    assert_refused_for(
        refused,
        {
            "hosting": "Pick whether uSync hosts this event or only lists it.",
            "eventType": "Pick what type of event this is.",
            "hostProfile": "Pick a host profile to post this event from.",
            "name": "Give the event a name.",
            "startsAt": PASSED,
        },
    )


async def test_a_hosted_lan_draft_needs_its_address(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_draft(client, host, **hosted_form(host, eventType="lan"))

    refused = await publish_draft(client, host, draft_id)

    assert_refused_for(refused, {"address": "Add where the event is held."})
    await pick_first_match(client, host, draft_id, CONVENTION_CENTER_ADDRESS)
    json_object(await publish_draft(client, host, draft_id))
    [event] = await hosted_events(client, host)
    assert (await event_page(client, event["id"]))["venue"] == "Columbus, OH"


@pytest.mark.parametrize(
    ("event_type", "message"),
    [
        ("convention", "uSync can't host a convention. List it instead."),
        ("league", "Leagues can't be posted yet."),
    ],
)
async def test_a_type_that_cant_be_hosted_is_refused_with_the_drafts_other_problems(
    client: httpx.AsyncClient, event_type: str, message: str
):
    host = await create_account("host")
    form = hosted_form(host, eventType=event_type, teamSize="4v3")
    draft_id = await start_draft(client, host, **form)

    refused = await publish_draft(client, host, draft_id)

    assert_refused_for(
        refused,
        {"eventType": message, "teamSize": "Both sides need the same team size."},
    )


async def test_values_saved_under_older_limits_are_each_reported_once(client: httpx.AsyncClient):
    host = await create_account("host")
    form = hosted_form(
        host,
        bestOf=99,
        startsAt="2030-01-01T18:00:00",
        signupForm={"questions": [{"label": ""}, {"type": "number"}]},
        **ENTRY_FUNDED | {"entryFeeCents": -1},
        maxEntrants=2,
        minEntrants=4,
    )
    draft_id = await start_outdated_draft(host, form)

    refused = await publish_draft(client, host, draft_id)

    assert_refused_for(
        refused,
        {
            "bestOf": NO_LONGER_ACCEPTED.format("best of"),
            "startsAt": NO_LONGER_ACCEPTED.format("starts at"),
            "signupForm": NO_LONGER_ACCEPTED.format("signup form"),
            "entryFeeCents": NO_LONGER_ACCEPTED.format("entry fee cents"),
            "minEntrants": "The minimum can't be more than the maximum.",
        },
    )


async def test_a_hosted_event_cant_charge_what_only_a_listed_one_may(client: httpx.AsyncClient):
    host = await create_account("host")
    form = hosted_form(host, hosting="listed", entryFeeCents=60_000, **ENTRY_FUNDED)
    draft_id = await start_draft(client, host, **form)
    await save(client, host, draft_id, hosting="hosted")

    refused = await publish_draft(client, host, draft_id)

    assert_refused_for(refused, {"entryFeeCents": "Entry fees are $1.00 to $500.00 per player."})


async def test_fields_a_hosted_event_doesnt_use_are_ignored_even_when_unusable(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    unused = {
        "renamedField": "old",
        "externalUrl": "http://example.gg",
        "prizeCents": -1,
        "regions": ["MARS"],
        "timezone": "Ohio",
        # Only LANs have one.
        "address": "x" * 301,
        "signupForm": {"questions": [{"label": "Region", "renamedField": "old"}], "old": 1},
        "payments": {"tiers": [{"name": "VIP", "renamedField": "old"}], "old": 1},
    }
    draft_id = await start_outdated_draft(host, hosted_form(host) | unused)

    json_object(await publish_draft(client, host, draft_id))

    [event] = await hosted_events(client, host)
    assert (await event_page(client, event["id"]))["venue"] == ""


async def test_an_offensive_draft_name_is_refused_on_the_name(
    client: httpx.AsyncClient, fake_openai: FakeOpenAI
):
    host = await create_account("host")
    draft_id = await start_draft(client, host, **hosted_form(host))
    fake_openai.flags_everything = True

    refused = await publish_draft(client, host, draft_id)

    assert_refused_for(refused, {"name": "This event name is not allowed. Please choose another."})
    assert await draft_ids(client, host) == [draft_id]


async def test_a_hosted_draft_follows_the_posting_permissions_and_event_limit(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(event_limit, "MAX_EVENTS_PER_ACCOUNT", 0)
    host, other = await create_account("host"), await create_account("host")
    # The form's problems wait until the host may post at all.
    form = hosted_form(host, bestOf=2)
    draft_id = await start_draft(client, host, **form | {"hostProfile": other.profile_public_id})

    not_theirs = await publish_draft(client, host, draft_id)

    assert_refused(not_theirs, 403, "Post events from a host profile.")
    await save(client, host, draft_id, hostProfile=host.profile_public_id)
    over_limit = await publish_draft(client, host, draft_id)
    assert_refused(over_limit, 409, "An account can have up to 0 published events.")


async def test_events_published_at_once_cant_pass_the_event_limit(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(event_limit, "MAX_EVENTS_PER_ACCOUNT", 1)
    host = await create_account("host")
    first, second = [await start_draft(client, host, **hosted_form(host)) for _ in range(2)]

    tries = await asyncio.gather(
        publish_draft(client, host, first),
        publish_draft(client, host, second),
        post_event(client, host),
    )

    assert sorted(response.status_code for response in tries) == [200, 409, 409]
    assert len(await hosted_events(client, host)) == 1


@pytest.mark.parametrize("starts_at", ["2020-01-01T18:00:00Z", "2020-01-01T18:00:00"])
async def test_an_event_cant_be_posted_with_a_start_that_has_passed(
    client: httpx.AsyncClient, starts_at: str
):
    host = await create_account("host")

    refused = await post_event(client, host, startsAt=starts_at)

    assert_refused_for(refused, {"startsAt": PASSED})


async def test_an_event_can_still_be_posted_without_a_utc_offset(client: httpx.AsyncClient):
    host = await create_account("host")

    page = await event_page(client, await posted(client, host, startsAt="2030-01-01T18:00:00"))

    # Read as the server's own time, as before.
    server_time = datetime(2030, 1, 1, 18).astimezone()
    assert datetime.fromisoformat(page["startsAt"]) == server_time
