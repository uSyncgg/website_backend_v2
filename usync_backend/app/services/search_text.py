from app.models.host_data import Events
from app.schemas.listing_edits import ListingValues
from app.services import event_permissions as permissions

# The text uSync staff wrote for search results names the event, its day and its place, and only
# staff can rewrite it. So once whoever runs the event changes one of those, the text goes, and
# seo_text builds one from the event as it is now.

# A league has a first day where the others have a start.
_NAMED_IN_TEXT = (
    "name",
    "game",
    "starts_at",
    "start_date",
    "end_date",
    "location",
    "address",
    "matched_address",
)


def clear_if_outdated(
    event: Events,
    acting: permissions.ActingOn | permissions.ActingOnWhole,
    before: ListingValues,
    after: ListingValues,
) -> None:
    """
    Call this in every change to an event's name, game, dates or place. The caller has locked the
    event, and commits.

    ::param before listing_values, for a listed or hosted event, and `after` once it's changed
    """

    if permissions.only_as_staff(acting.actor, acting.action):
        return
    if any(getattr(before, fact) != getattr(after, fact) for fact in _NAMED_IN_TEXT):
        event.seo_title = None
        event.seo_description = None
