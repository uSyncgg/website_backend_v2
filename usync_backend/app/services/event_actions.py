from typing import Literal

# The named actions on an event. event_permissions decides who may do each (ADR backend-0007) and
# event_lifecycle when (ADR backend-0008); both key their tables on these names, so they live apart
# from either.

Action = Literal[
    # One action backs canManage on the event page and in event lists, so they can't disagree.
    "manage_event",
    # Backs isEventOwner on the event page and in event lists.
    "act_as_event_owner",
    # What a host typed can be more than the public pin says, such as a unit number.
    "see_address",
    # A listed LAN's bracket takes its entrants from paid pass orders. A read does it, so not anyone's.
    "reconcile_listed_bracket_entrants",
    "edit_best_of",
    # Split from edit_best_of because a listed LAN's bracket only lets its best of change.
    "edit_details",
    # Checked inside edit_details, as few staff may: its entry fee, prize and payout settings, and
    # opening sign-ups, which can take a guaranteed prize from the host's wallet.
    "change_hosts_money",
    # Split from edit_details because that one, on a listed LAN, is about its bracket.
    "edit_listed_details",
    # Split from edit_listed_details because staff can also fix one that's over.
    "edit_any_listed_details",
    # Checked inside edit_listed_details, which goes on once the event has begun: moving its start
    # then could bring a finished event back.
    "move_listed_start",
    # Split from move_listed_start because staff can also move the start of one that has begun.
    "move_any_listed_start",
    # The rest of what only uSync staff change of a listed event, each checked inside the edit
    # (edit_any_listed_details), as the event's owner uses the same form.
    "set_past_listed_start",
    "verify_listed_event",
    "write_listed_search_text",
    "move_league_between_parents",
    "move_listed_lan_to_canada",
    # Checked inside edit_details, which goes on once the event is Live: moving a LAN to another
    # timezone moves its start.
    "move_hosted_start",
    # Split from move_hosted_start because uSync staff can also correct the timezone of one that has
    # begun.
    "move_any_hosted_start",
    # What there is to edit, which is more than its page shows. Allowed when editing isn't.
    "see_listed_details",
    "delay",
    "delay_any_lan",
    "remove_entrant",
    "save_draft",
    "publish",
    "reset_draft",
    "rule_on_match",
    "see_decisions",
    "revert_ruling",
    "see_issue_queue",
    "claim_issue",
    "dismiss_issue",
    "join_match_chat",
    "delete_event",
    # Split from delete_event because staff can delete at any stage.
    "delete_any_event",
    # Only a listed LAN's bracket: the listing stays.
    "delete_listed_bracket",
    "invite_event_admin",
    # Split from step_down_as_event_admin because removing someone else needs the owner's say.
    "remove_event_admin",
    "step_down_as_event_admin",
    "accept_admin_invite",
    "decline_admin_invite",
    # On the account being invited. Split in two because the service checks that it isn't
    # already invited between them, and that order decides which refusal is shown.
    "be_invited_as_event_admin",
    "be_invited_while_signed_up",
    "cancel_event",
    "convert_event",
    # Posting is from the account's own profile, so an event's money and can't-play rules follow the
    # account that posted it. Split in two because only a hosted event needs bracket hosting on.
    "post_listed_event",
    "post_hosted_event",
    # Create, edit and delete one, and change its images. It isn't an event, so it has no stages.
    "manage_league_parent",
    # Split from post_listed_event because it's from no profile, so the event has no owner.
    "post_unowned_event",
    # Checked inside posting a league, or moving one that nobody owns, under a League Parent with an
    # owner, who becomes the league's.
    "give_division_to_parents_owner",
    # The search that also finds Canadian addresses. Hosts' own needs only a login.
    "search_addresses_as_staff",
    # Past and Cancelled Events too, which listings leave out.
    "find_listed_events",
    # Who claimed what, with their contact and proof picture.
    "see_event_claims",
    # On the listing the claim is for: a listed event, platform or league parent.
    "approve_event_claim",
    # Split from approve_event_claim because one that can't be approved any more can still be rejected.
    "reject_event_claim",
    # Taking a listing back from the host whose claim was approved.
    "undo_event_claim",
    # Checked before every side action: whoever runs a listed LAN enters its results, so its teams
    # can't.
    "side_action",
    "register",
    "request_auto_pay",
    "set_roster",
    "pull_out",
    # Split from pull_out because a solo entrant is the player, who may pull it out too.
    "pull_out_of_solo_event",
    "report_result",
    "report_no_show",
    "dispute_after_advancing",
    "call_admin",
    # Can't play: those running the event would be judging their own matches.
    "sign_up_to_play",
    "be_picked_to_play",
    "be_published_playing",
    # Restated per event although require_admin only lets staff through its own routes, so staff rules
    # sit next to everyone else's. Those who run a listed LAN have routes of their own.
    "create_listed_bracket",
    "see_listed_bracket_entrants",
    "add_listed_bracket_entrant",
    "change_listed_bracket_entrant",
    "remove_listed_bracket_entrant",
    "reset_published_bracket",
    "preview_playoff",
    "check_playoff",
    "build_playoff",
    "reset_playoff",
    "cancel_any_event",
    # Checked inside cancel_any_event once the event is locked: its money decides which staff may.
    "cancel_event_that_held_money",
]
