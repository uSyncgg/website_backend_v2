import logging
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import AfterCommit
from app.models.brackets import NotificationData
from app.models.event_claims import EventClaims
from app.services import BASE_URL
from app.services.claimed_listings import ClaimedListing
from app.services.email import send_event_claim_outcome
from app.services.notifications import notify

# Telling a host what became of their Event Claim: in the app, with the change, and by email to their
# account's address once it has committed. Both say "uSync staff", never who, so hosts contact uSync
# and not that person. Neither ever has the staff's own note.

logger = logging.getLogger(__name__)

CONTACT_USYNC = "contact us at contact@usync.gg"


@dataclass(frozen=True)
class OutcomeEmail:
    """
    An email to send once the change is committed (send_after_commit).

    ::param paragraphs plain text
    ::param link its button's text and where it goes, if it has one
    """

    to: str
    subject: str
    paragraphs: Sequence[str]
    link: tuple[str, str] | None


def tell_approved(
    claim: EventClaims, listing: ClaimedListing, email: str, db: AsyncSession
) -> OutcomeEmail:
    """
    Tells the host they own the listing now. Call it once for a claim, even one that covers several
    listings.

    ::param email their account's
    """

    contact_to_change = not listing.owner_can_change_it
    notify(
        db,
        [claim.account_id],
        "event_claim_approved",
        {**_about(listing), "contact_to_change": contact_to_change},
    )
    approved = (
        f"uSync staff approved your claim for {listing.name}. It's yours on uSync now, and you're "
        "shown as its host."
    )
    paragraphs = [approved]
    if contact_to_change:
        paragraphs.append(f"To change its details, {CONTACT_USYNC}.")
    return OutcomeEmail(
        to=email,
        subject=f"You now own {listing.name} on uSync",
        paragraphs=paragraphs,
        link=_link(listing),
    )


def tell_rejected(
    claim: EventClaims, listing: ClaimedListing, email: str, db: AsyncSession
) -> OutcomeEmail:
    """tell_approved, for a rejected claim. It gives the claim's reason_for_host."""

    if claim.reason_for_host is None:
        raise ValueError(f"Claim {claim.id} was rejected without a reason")
    notify(
        db,
        [claim.account_id],
        "event_claim_rejected",
        {**_about(listing), "reason": claim.reason_for_host},
    )
    return OutcomeEmail(
        to=email,
        subject=f"Your claim for {listing.name} wasn't approved",
        paragraphs=[
            f"uSync staff didn't approve your claim for {listing.name}.",
            claim.reason_for_host,
        ],
        link=_link(listing),
    )


def tell_undone(
    claim: EventClaims, listing: ClaimedListing, email: str, reason_for_host: str, db: AsyncSession
) -> OutcomeEmail:
    """tell_approved, for an approval that was undone, once for a claim too."""

    notify(
        db,
        [claim.account_id],
        "event_claim_undone",
        {**_about(listing), "reason": reason_for_host},
    )
    undone = (
        f"uSync staff undid the approval of your claim for {listing.name}, so you don't own it on "
        "uSync any more."
    )
    return OutcomeEmail(
        to=email,
        subject=f"You no longer own {listing.name} on uSync",
        paragraphs=[
            undone,
            reason_for_host,
            f"You can claim it again from its page. If you think this is a mistake, {CONTACT_USYNC}.",
        ],
        link=_link(listing),
    )


def send_after_commit(emails: Sequence[OutcomeEmail], after_commit: AfterCommit) -> None:
    """Call it once the change is committed. Sent after the response, and a failure is only logged."""

    for email in emails:
        after_commit.background_tasks.add_task(_send, email)


async def _send(email: OutcomeEmail) -> None:
    try:
        await send_event_claim_outcome(email.to, email.subject, email.paragraphs, email.link)
    except Exception:
        logger.exception("Could not email a host about their claim: %s", email.subject)


def _about(listing: ClaimedListing) -> NotificationData:
    about: NotificationData = {"event_id": listing.target.public_id, "event_name": listing.name}
    return about if listing.path is None else {**about, "event_path": listing.path}


def _link(listing: ClaimedListing) -> tuple[str, str] | None:
    return None if listing.path is None else (f"See {listing.name}", f"{BASE_URL}{listing.path}")
