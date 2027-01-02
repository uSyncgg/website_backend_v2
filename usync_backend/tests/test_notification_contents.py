import uuid

import httpx

from app.services.sweeper import sweep_once
from tests.support.accounts import create_account, create_staff
from tests.support.completed_events import complete_event
from tests.support.event_issues import report_conflicting_scores
from tests.support.fake_stripe import FakeStripe, send_webhook
from tests.support.hosted_events import (
    add_entries,
    add_entry,
    add_event_admin,
    cancel_as_staff,
    create_event,
    create_team,
    invite_event_admin,
    live_event,
)
from tests.support.money import fund_wallet
from tests.support.notifications import about_event, notifications, read_all_notifications
from tests.support.responses import api_schemas, json_list, json_object

# The API drops any field its response types leave out, without an error. So these check exactly
# what each notification contains, and that keys its type doesn't use are absent.


async def test_a_disputed_match_tells_every_picked_player_the_host_and_event_admins(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client)
    admin = await add_event_admin(client, event)
    first, second = entries[0], entries[3]
    await report_conflicting_scores(client, event, entries)

    about_match = about_event(event) | {"match_id": "r0m0"}
    for player in first.team.players:
        assert await notifications(client, player) == {
            "match_ready": about_match | {"opponent": second.team.name},
            "score_disputed": about_match | {"opponent": second.team.name},
            "sign_ups_closed": about_event(event),
        }
    for player in second.team.players:
        assert await notifications(client, player) == {
            "match_ready": about_match | {"opponent": first.team.name},
            "opponent_reported": about_match | {"opponent": first.team.name},
            "score_disputed": about_match | {"opponent": first.team.name},
            "sign_ups_closed": about_event(event),
        }
    issue_opened = {
        "issue_opened": about_match
        | {
            "issue_type": "dispute",
            "label": "Disputed score",
            "summary": f"{first.team.name} vs {second.team.name}: each side says it won.",
        }
    }
    assert await notifications(client, event.host) == issue_opened | {
        "admin_joined": about_event(event) | {"player": admin.username}
    }
    assert await notifications(client, admin) == issue_opened


async def test_an_event_admin_invite_shows_in_admin_invites_and_not_as_a_notification(
    client: httpx.AsyncClient,
):
    event, invited = await create_event(), await create_account()
    sent = await invite_event_admin(client, event, event.host, invited)
    assert sent.status_code == 200, sent.text

    admin_invites = json_list(await client.get("/brackets/admin-invites", headers=invited.headers))

    assert [invite["eventId"] for invite in admin_invites] == [event.public_id]
    assert await notifications(client, invited) == {}


async def test_an_auto_pay_request_says_who_asked_and_for_how_much(client: httpx.AsyncClient):
    event = await create_event(team_size=2, entry_fee_cents=1250)
    team = await create_team(2)
    captain, teammate = team.players
    asked = await client.post(
        f"/brackets/{event.public_id}/auto-pay-requests",
        json={"teamId": team.public_id, "players": [teammate.profile_public_id]},
        headers=captain.headers,
    )
    assert asked.status_code == 204, asked.text

    assert await notifications(client, teammate) == {
        "auto_pay_requested": about_event(event)
        | {"team_name": team.name, "from": captain.username, "amount_cents": 1250}
    }


async def test_a_cancelled_event_says_who_cancelled_it_and_what_was_refunded(
    client: httpx.AsyncClient,
):
    event = await create_event(team_size=1, entry_fee_cents=1000)
    entry = await add_entry(event, await create_team(1))
    cancelled = await cancel_as_staff(client, event, await create_staff())
    assert cancelled.status_code == 200, cancelled.text

    assert await notifications(client, entry.team.captain) == {
        "entry_refunded": about_event(event) | {"amount_cents": 1000},
        "event_cancelled": about_event(event) | {"reason": "admin"},
    }


async def test_a_payout_says_what_the_winner_and_the_host_earned(client: httpx.AsyncClient):
    event = await create_event(team_size=1, entry_fee_cents=1000, host_cut_bps=1000)
    entries = await add_entries(event, 2, players=1)
    await complete_event(event, entries)
    await sweep_once()

    # The 2000 event pool, less uSync's 5%, then the host's 10%.
    assert await notifications(client, entries[0].team.captain) == {
        "prize_paid": about_event(event) | {"amount_cents": 1710, "placement": 1}
    }
    assert await notifications(client, event.host) == {
        "host_payout": about_event(event) | {"amount_cents": 190}
    }


async def test_wallet_notifications_have_their_amount_and_reason(
    client: httpx.AsyncClient, fake_stripe: FakeStripe
):
    player, staff = await create_account(), await create_staff()
    deposit = await client.post(
        "/wallet/deposits",
        json={"amountCents": 1000, "idempotencyKey": str(uuid.uuid4())},
        headers=player.headers,
    )
    assert deposit.status_code == 200, deposit.text
    [payment_intent] = fake_stripe.payment_intents.values()
    paid = await send_webhook(
        client, "payment_intent.succeeded", payment_intent | {"status": "succeeded"}
    )
    assert paid.status_code == 200, paid.text
    await fund_wallet(player, earnings_cents=500)
    withdrawal = await client.post(
        "/wallet/withdrawals",
        json={"all": True, "idempotencyKey": str(uuid.uuid4())},
        headers=player.headers,
    )
    assert withdrawal.status_code == 200, withdrawal.text
    pending = json_object(
        await client.get("/admin/withdrawals", params={"status": "pending"}, headers=staff.headers)
    )
    returned = await client.post(
        f"/admin/withdrawals/{pending['items'][0]['id']}/return",
        json={"reason": "Wrong payout details"},
        headers=staff.headers,
    )
    assert returned.status_code == 200, returned.text

    assert await notifications(client, player) == {
        "wallet_deposit": {"amount_cents": 1000},
        "withdrawal_requested": {"amount_cents": 500},
        "withdrawal_returned": {"amount_cents": 500, "reason": "Wrong payout details"},
    }


async def test_marking_notifications_read_returns_them_with_their_contents(
    client: httpx.AsyncClient,
):
    event, entries = await live_event(client)
    captain = entries[0].team.captain

    read = await read_all_notifications(client, captain)

    [notification] = [n for n in read if n["type"] == "match_ready"]
    assert notification["read"] is True
    assert notification["data"] == about_event(event) | {
        "match_id": "r0m0",
        "opponent": entries[3].team.name,
    }


async def test_the_api_schema_has_one_notification_type_with_every_key_optional(
    client: httpx.AsyncClient,
):
    schemas = await api_schemas(client)

    data = schemas["NotificationOut"]["properties"]["data"]
    assert data == {"$ref": "#/components/schemas/NotificationData"}
    assert "required" not in schemas["NotificationData"]
    assert {"from", "amount_cents", "placement"} <= set(schemas["NotificationData"]["properties"])


async def test_the_api_schema_lists_every_notification_type(client: httpx.AsyncClient):
    schemas = await api_schemas(client)

    assert set(schemas["NotificationOut"]["properties"]["type"].get("enum", [])) == {
        "team_joined",
        "team_signed_up",
        "team_pending",
        "entry_dropped",
        "sign_ups_closed",
        "event_delayed",
        "event_moved",
        "match_ready",
        "opponent_reported",
        "score_disputed",
        "no_show_reported",
        "issue_opened",
        "admin_joined",
        "team_ownership",
        "prize_paid",
        "host_payout",
        "auto_pay_requested",
        "entry_fee_paid",
        "entry_refunded",
        "event_cancelled",
        "staff_changed_event",
        "event_deleted",
        "event_claim_approved",
        "event_claim_rejected",
        "event_claim_undone",
        "wallet_deposit",
        "wallet_frozen",
        "wallet_adjusted",
        "deposit_refunded",
        "withdrawal_requested",
        "withdrawal_completed",
        "withdrawal_returned",
    }
