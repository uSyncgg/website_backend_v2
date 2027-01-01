from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tests.support.accounts import Account, create_account, create_staff, make_staff
from tests.support.address_search import change_address, reference_to
from tests.support.audit_log import logged_details, staff_actions_logged
from tests.support.event_images import remove_event_image, uploaded_to_event
from tests.support.event_issues import event_issue_queue
from tests.support.event_permissions import ACTIONS, ALLOWED, World, build_world
from tests.support.fake_nominatim import WRIGLEY_FIELD, FakeNominatim
from tests.support.fake_supabase import FakeSupabase
from tests.support.hosted_events import (
    HostedEvent,
    add_entries,
    add_event_admin,
    award,
    create_event,
    entry_ids,
    event_page,
    invite_event_admin,
    live_event,
    publish_bracket,
    rule,
    save_draft_bracket,
)
from tests.support.notifications import about_event, notifications, told_of_staff
from tests.support.responses import assert_refused, json_list, json_object
from tests.support.whole_events import cancel

# uSync staff running a hosted event as its event admins do, such as one whose host disappeared. Who
# may do each action is in the event permission table. This is what staff leave behind: a record in
# the admin audit log, and an owner who knows that uSync staff did it but not who.

ONLY_MONEY_STAFF = (
    "Only uSync staff allowed to manage money can change this event's entry fee and prize or open "
    "its sign-ups."
)
ADDRESS = "1060 W Addison St"


@dataclass(frozen=True)
class StaffAction:
    """A row of the permissions table: what the audit log calls it, and what its owner is told."""

    name: str
    logged_as: str
    told: str


STAFF_ACTIONS = [
    StaffAction("edit_description", "event_edit", "edited {}."),
    StaffAction("edit_best_of", "event_edit", "edited {}."),
    StaffAction("delay", "event_delay", "moved the start of {}."),
    StaffAction("remove_entrant", "event_entrant_remove", "removed an entrant from {}."),
    StaffAction("save_draft", "event_draft_save", "seeded the bracket for {}."),
    StaffAction("reset_draft", "event_draft_reset", "reset the draft bracket for {}."),
    StaffAction("publish", "event_publish", "published the bracket for {}."),
    StaffAction("rule_on_match", "event_match_ruling", "ruled on a match in {}."),
    StaffAction("revert_ruling", "event_ruling_revert", "reverted a ruling in {}."),
    StaffAction("claim_issue", "event_issue_claim", "are looking into an issue in {}."),
    StaffAction("dismiss_issue", "event_issue_dismiss", "dismissed an issue in {}."),
    StaffAction("join_match_chat", "event_chat_join", "joined a match chat in {}."),
]
each_action = pytest.mark.parametrize("action", STAFF_ACTIONS, ids=lambda action: action.name)


async def world_for(client: httpx.AsyncClient, action: StaffAction) -> World:
    return await build_world(client, "hosted", ACTIONS[action.name].stage, entered=True)


def edit(client: httpx.AsyncClient, event: HostedEvent, account: Account, **changes: Any) -> Any:
    return client.patch(f"/brackets/{event.public_id}", json=changes, headers=account.headers)


@each_action
async def test_a_staff_action_is_logged_and_the_owner_told_without_a_name(
    client: httpx.AsyncClient, fake_realtime: None, action: StaffAction
):
    world, staff = await world_for(client, action), await create_staff(can_manage_money=False)
    name = (await event_page(client, world.public_id))["name"]

    assert await ACTIONS[action.name].perform(client, world, staff) == ALLOWED

    details = await logged_details(action.logged_as, staff)
    assert (details["event_id"], details["event_name"]) == (world.public_id, name)
    assert await told_of_staff(client, world.owner) == [
        {
            "event_id": world.public_id,
            "event_name": name,
            "summary": f"uSync staff {action.told.format(name)}",
        }
    ]
    assert await told_of_staff(client, world.accepted_admin) == []


@each_action
@pytest.mark.parametrize("role", ["owner", "accepted_admin"])
async def test_staff_who_run_the_event_themselves_arent_logged(
    client: httpx.AsyncClient, fake_realtime: None, action: StaffAction, role: str
):
    world = await world_for(client, action)
    account = world.owner if role == "owner" else world.accepted_admin
    await make_staff(account)

    assert await ACTIONS[action.name].perform(client, world, account) == ALLOWED

    assert await staff_actions_logged(action.logged_as) == []
    assert await told_of_staff(client, world.owner) == []


# ---- what the log says ---------------------------------------------------------------------


async def test_an_edit_is_logged_with_what_it_changed(client: httpx.AsyncClient):
    event, staff = await create_event(description="Old text"), await create_staff()

    edited = await edit(
        client,
        event,
        staff,
        name="Rescued Cup",
        description="New text",
        bestOf=3,
        restrictions=["No subs", "18+"],
        registrationOpen=False,
    )

    page = json_object(edited)
    assert (page["name"], page["registrationOpen"]) == ("Rescued Cup", False)
    assert await logged_details("event_edit", staff) == {
        "event_id": event.public_id,
        "event_name": "Rescued Cup",
        "old_name": event.name,
        "new_name": "Rescued Cup",
        "old_description": "Old text",
        "new_description": "New text",
        "old_restrictions": "",
        "new_restrictions": "No subs; 18+",
        "old_registration_open": True,
        "new_registration_open": False,
    }


async def test_an_edit_that_changes_nothing_isnt_logged(client: httpx.AsyncClient):
    event, staff = await create_event(), await create_staff()

    json_object(await edit(client, event, staff, bestOf=3))

    assert await staff_actions_logged("event_edit") == []
    assert await told_of_staff(client, event.host) == []


async def test_a_ruling_is_logged_with_the_result_before_and_after(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    staff = await create_staff(can_manage_money=False)
    about = {"event_id": event.public_id, "event_name": event.name, "match": "r0m0"}

    await rule(client, event, "r0m0", award("a", best_of=3), staff)

    assert await logged_details("event_match_ruling", staff) == {
        **about,
        "ruling": "award",
        "old_status": "ready",
        "new_status": "complete",
        "old_score_a": None,
        "new_score_a": 2,
        "old_score_b": None,
        "new_score_b": 0,
        "old_winner": None,
        "new_winner": str(entries[0].id),
    }


async def test_seeding_is_logged_with_the_order_before_and_after(client: httpx.AsyncClient):
    event, staff = await create_event(), await create_staff()
    entries = await add_entries(event, 4)
    seeds, names = entry_ids(entries), [entry.team.name for entry in entries]
    json_object(await save_draft_bracket(client, event, seeds, event.host))

    json_object(await save_draft_bracket(client, event, seeds[::-1], staff))

    details = await logged_details("event_draft_save", staff)
    assert (details["old_seeds"], details["new_seeds"]) == (
        "; ".join(names),
        "; ".join(names[::-1]),
    )


async def test_changing_an_image_is_logged_with_the_old_and_new_one(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    event, staff = await create_event(), await create_staff(can_manage_money=False)
    old = await uploaded_to_event(client, event.host, event.public_id, "banner")

    new = await uploaded_to_event(client, staff, event.public_id, "banner")

    details = await logged_details("event_edit", staff)
    assert (details["old_banner"], details["new_banner"]) == (old, new)
    [told] = await told_of_staff(client, event.host)
    assert told["summary"] == f"uSync staff edited {event.name}."


async def test_removing_an_image_it_doesnt_have_isnt_logged(client: httpx.AsyncClient):
    event, staff = await create_event(), await create_staff()

    json_object(await remove_event_image(client, staff, event.public_id, "banner"))

    assert await staff_actions_logged("event_edit") == []


async def test_changing_a_lans_address_is_logged_with_the_old_and_new_one(
    client: httpx.AsyncClient, fake_nominatim: FakeNominatim
):
    fake_nominatim.places[ADDRESS] = [WRIGLEY_FIELD]
    event, staff = await create_event(event_type="lan"), await create_staff(can_manage_money=False)
    reference = await reference_to(client, staff, ADDRESS)

    json_object(await change_address(client, staff, event.public_id, ADDRESS, reference))

    details = await logged_details("event_edit", staff)
    assert (details["old_address"], details["new_address"]) == (None, ADDRESS)
    assert details["new_matched_address"] == WRIGLEY_FIELD["display_name"]
    assert len(await told_of_staff(client, event.host)) == 1


# ---- the host's money ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "changes",
    [
        {"entryFeeCents": 500, "prizeFunding": "entry_funded", "payoutStructure": [10_000]},
        {"payoutStructure": [6_000, 4_000]},
        {"prize": "A trophy"},
        {"name": "Rescued Cup", "prize": "A trophy"},
    ],
    ids=["entry fee", "payouts", "prize text", "with another detail"],
)
async def test_only_money_staff_change_the_entry_fee_and_prize(
    client: httpx.AsyncClient, changes: dict[str, Any]
):
    event = await create_event(entry_fee_cents=300)
    changes = {
        "entryFeeCents": 300,
        "prizeFunding": "entry_funded",
        "payoutStructure": [10_000],
        "hostCutBps": 0,
    } | changes
    before = await event_page(client, event)

    refused = await edit(client, event, await create_staff(can_manage_money=False), **changes)

    assert_refused(refused, 403, ONLY_MONEY_STAFF)
    assert await event_page(client, event) == before
    json_object(await edit(client, event, await create_staff(), **changes))


@pytest.mark.parametrize(
    "unchanged",
    [
        {"prize": " $100 "},
        {
            "entryFeeCents": 300,
            "prizeFunding": "entry_funded",
            "payoutStructure": [10_000],
            "hostCutBps": 0,
        },
    ],
    ids=["prize text", "entry fee and payouts"],
)
@pytest.mark.parametrize("entrants", [0, 1])
async def test_any_staff_can_send_the_entry_fee_and_prize_back_as_they_are(
    client: httpx.AsyncClient, unchanged: dict[str, Any], entrants: int
):
    event = await create_event(entry_fee_cents=300, prize="$100")
    await add_entries(event, entrants)
    staff = await create_staff(can_manage_money=False)

    edited = json_object(await edit(client, event, staff, description="New text", **unchanged))

    assert edited["description"] == "New text"
    details = await logged_details("event_edit", staff)
    assert {key for key in details if key.startswith("new_")} == {"new_description"}


async def test_any_staff_can_send_a_free_events_entry_fee_back(client: httpx.AsyncClient):
    event, staff = await create_event(), await create_staff(can_manage_money=False)

    json_object(await edit(client, event, staff, entryFeeCents=0, prizeFunding=None, prize=""))

    assert await staff_actions_logged("event_edit") == []


async def test_only_money_staff_open_sign_ups(
    client: httpx.AsyncClient,
):
    event = await create_event(registration_open=False)
    staff, money_staff = await create_staff(can_manage_money=False), await create_staff()

    refused = await edit(client, event, staff, registrationOpen=True)

    assert_refused(refused, 403, ONLY_MONEY_STAFF)
    assert (await event_page(client, event))["registrationOpen"] is False
    opened = json_object(await edit(client, event, money_staff, registrationOpen=True))
    assert opened["registrationOpen"] is True
    # Any staff can close them, and saying they stay open changes nothing.
    json_object(await edit(client, event, staff, registrationOpen=True, bestOf=5))
    closed = json_object(await edit(client, event, staff, registrationOpen=False))
    assert closed["registrationOpen"] is False


@pytest.mark.parametrize("money_access", [True, False])
async def test_the_event_page_says_what_staff_can_do(client: httpx.AsyncClient, money_access: bool):
    event = await create_event()

    page = await event_page(client, event, await create_staff(can_manage_money=money_access))

    assert (page["canManage"], page["canChangeHostsMoney"]) == (True, money_access)
    host_page = await event_page(client, event, event.host)
    assert (host_page["canManage"], host_page["canChangeHostsMoney"]) == (True, True)
    visitor_page = await event_page(client, event)
    assert (visitor_page["canManage"], visitor_page["canChangeHostsMoney"]) == (False, False)


# ---- limits --------------------------------------------------------------------------------


async def test_staff_cant_invite_admins_to_or_cancel_as_the_owner(client: httpx.AsyncClient):
    event, staff = await create_event(), await create_staff()

    invited = await invite_event_admin(client, event, staff, await create_account())
    cancelled = await cancel(client, event.public_id, staff)

    assert_refused(invited, 404, "Event not found.")
    assert_refused(cancelled, 404, "Event not found.")


async def test_staff_cant_delay_or_reseed_a_live_event_either(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    staff = await create_staff()

    delayed = await client.post(
        f"/brackets/{event.public_id}/delays",
        json={"startsAt": "2031-01-01T18:00:00Z"},
        headers=staff.headers,
    )
    reseeded = await save_draft_bracket(client, event, entry_ids(entries), staff)

    assert_refused(delayed, 409, "The bracket is live, so the start can't be delayed.")
    assert_refused(reseeded, 409, "The bracket is already live. Reset it to reseed.")


async def test_staff_finish_an_event_whose_host_disappeared(client: httpx.AsyncClient):
    event, staff = await create_event(), await create_staff(can_manage_money=False)
    seeds = entry_ids(await add_entries(event, 4))

    json_object(await save_draft_bracket(client, event, seeds, staff))
    json_object(await publish_bracket(client, event, staff))
    for match in ("r0m0", "r0m1", "r1m0"):
        page = await rule(client, event, match, award("a", best_of=3), staff)

    assert page["stage"] == "complete"
    assert page["standings"][0]["entrantId"] == seeds[0]


# ---- match chats and the queue -------------------------------------------------------------


async def test_staff_join_a_match_chat_once_and_talk_in_it(
    client: httpx.AsyncClient, fake_realtime: None
):
    event, entries = await live_event(client)
    staff = await create_staff(can_manage_money=False)
    join = f"/brackets/{event.public_id}/matches/r0m0/chat/join"

    chat = json_object(await client.post(join, headers=staff.headers))
    json_object(await client.post(join, headers=staff.headers))

    messages = f"/chats/{chat['id']}/messages"
    sent = await client.post(messages, json={"body": "How can I help?"}, headers=staff.headers)
    player = entries[0].team.captain
    json_object(await client.post(messages, json={"body": "Hi"}, headers=player.headers))
    seen = json_list(await client.get(messages, headers=player.headers))
    assert [
        (message["senderRole"], message["senderName"], message["body"]) for message in seen
    ] == [
        ("system", None, "uSync Staff joined the chat."),
        ("admin", "uSync Staff", "How can I help?"),
        ("player", player.username, "Hi"),
    ]
    # Nothing in it says which staff member it is, for players or in what's sent to them live.
    assert seen[1]["senderProfileId"] is None
    assert json_object(sent) == seen[1]
    assert staff.username not in str(seen)
    assert len(await staff_actions_logged("event_chat_join")) == 1


async def test_staff_who_help_run_the_event_chat_under_their_own_name(
    client: httpx.AsyncClient, fake_realtime: None
):
    event, entries = await live_event(client)
    staff = await add_event_admin(client, event)
    await make_staff(staff)

    chat = json_object(
        await client.post(
            f"/brackets/{event.public_id}/matches/r0m0/chat/join", headers=staff.headers
        )
    )
    messages = f"/chats/{chat['id']}/messages"
    json_object(await client.post(messages, json={"body": "Hello"}, headers=staff.headers))

    seen = json_list(await client.get(messages, headers=entries[0].team.captain.headers))
    assert [(message["senderName"], message["body"]) for message in seen] == [
        (None, f"{staff.username} (Event Admin) joined the chat."),
        (staff.username, "Hello"),
    ]


async def test_looking_at_the_queue_isnt_logged(client: httpx.AsyncClient):
    event, _ = await live_event(client)

    queue = await event_issue_queue(client, event, await create_staff())

    assert queue == {"open": [], "closed": []}
    assert await told_of_staff(client, event.host) == []


# ---- who is told ---------------------------------------------------------------------------


async def test_the_owner_is_told_staff_reset_their_published_bracket(client: httpx.AsyncClient):
    event, _ = await live_event(client)
    staff = await create_staff()

    reset = await client.delete(f"/admin/events/{event.public_id}/bracket", headers=staff.headers)

    assert reset.is_success, reset.text
    assert (await notifications(client, event.host))["staff_changed_event"] == {
        **about_event(event),
        "summary": f"uSync staff reset the published bracket for {event.name}.",
    }
    assert len(await staff_actions_logged("event_bracket_reset")) == 1


async def test_running_a_listed_lans_bracket_is_logged_and_told_too(client: httpx.AsyncClient):
    world = await build_world(client, "listed", "open", entered=False)
    name = (await event_page(client, world.public_id))["name"]
    told_before = await told_of_staff(client, world.owner)

    for action in ("save_draft", "publish", "rule_on_match"):
        assert await ACTIONS[action].perform(client, world, world.manager) == ALLOWED, action

    told = await told_of_staff(client, world.owner)
    assert [data["summary"] for data in told[: len(told) - len(told_before)]] == [
        f"uSync staff ruled on a match in {name}.",
        f"uSync staff published the bracket for {name}.",
        f"uSync staff seeded the bracket for {name}.",
    ]
    for logged_as in ("event_draft_save", "event_publish", "event_match_ruling"):
        assert len(await staff_actions_logged(logged_as)) == 1
