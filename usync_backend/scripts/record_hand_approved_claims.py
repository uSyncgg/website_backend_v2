"""
Records the Event Claims that were approved by editing the database, before uSync staff could review
them on the site. One-off, for the deploy of uSyncgg/home-repository#176: delete it afterwards.

Without --write it's a dry run, in a transaction the database itself keeps read-only.

How to run it on production, from usync_backend/, with production's settings in .env.prod:

    1. Run the migrations (`alembic upgrade head`). This needs a4e7c2d95b16, and fails without it.
    2. uv run --locked --env-file .env.prod python scripts/record_hand_approved_claims.py
    3. Check the "Database" line, and go through the rest, above all what loses its badge.
    4. The same command with --write, before anyone reviews or undoes a claim on the Claims tab.

It uses ASYNC_SUPABASE_CONNECTION_URL. Without --env-file, that's the one in .env. The new backend can
already be running. Cached lists, such as the verified events, catch up within an hour.

Every listed event, platform and League Parent with an owner but no host gets its owner's host
profile. The owner's claim on it, waiting or already marked approved, becomes the approved claim they
got it from. With no claim of its own, a division without a host comes with the claim on its League
Parent, if this records that one for the same owner. A listing without either keeps no claim, as its
owner may have posted it.

It leaves alone, and lists: owners without a host profile, every other waiting claim, divisions nobody
owns, and whatever it doesn't expect. Hosted events are never changed. It tells no host anything.

Running it again only does what wasn't possible before, such as for an owner who has made a host
profile since.
"""

import argparse
import asyncio
import sys
import uuid
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core import clock
from app.core.db import AsyncSessionLocal, engine
from app.models.event_claims import EventClaims
from app.models.host_data import Events, LeagueParentEvents, WagerEvents, XpEvents
from app.models.users import Profiles, UsersParent
from app.services.account_lock import lock_account_if_any
from app.services.claimed_divisions import ClaimedDivision, divisions_of
from app.services.claimed_listings import ClaimedListing, claimed_listings
from app.services.event_identity import ClaimedOwner, give_owner, lock_listings
from app.services.event_lifecycle import is_cancelled

STAFF_NOTE = "Approved by hand, before uSync staff reviewed claims on the site."
# What Postgres answers when someone changed a row since this transaction began, or a deadlock.
CHANGED_MEANWHILE = ("40001", "40P01")


@dataclass(frozen=True)
class Claim:
    row: EventClaims
    account: UsersParent


@dataclass(frozen=True)
class Change:
    """
    ::param claim the one its owner got it from: its own, or its League Parent's. None if neither
    ::param gets_host whether it shows no host yet
    """

    listing: ClaimedListing
    owner: UsersParent
    host_profile: Profiles
    claim: Claim | None
    gets_host: bool

    @property
    def loses_badge(self) -> bool:
        return self.gets_host and self.listing.loses_badge_with(self.owner)


@dataclass(frozen=True)
class Report:
    """What to change, and for everything left alone, a line that says why."""

    changes: Sequence[Change]
    without_profile: Sequence[str]
    waiting: Sequence[str]
    ownerless_divisions: Sequence[str]
    unexpected: Sequence[str]


# ---- working out what to do ---------------------------------------------------------------


async def work_out(db: AsyncSession) -> Report:
    broken = await _ids_without_listing(db)
    claims = await _claims(db)
    listings = await claimed_listings(await _ids_to_look_at(claims, db) - broken, db)
    owned = {
        event_id: listing
        for event_id, listing in listings.items()
        if listing.event.hosting != "hosted" and listing.event.user_id is not None
    }
    divisions = await divisions_of(
        [event_id for event_id, listing in owned.items() if listing.kind == "league_parent"], db
    )
    unexpected = [
        f"event {event_id} has an owner or a claim, but no platform or League Parent goes with it"
        for event_id in sorted(broken)
    ]
    changes, without_profile = await _changes(owned, claims, unexpected, db)
    changes = _with_parents_claims(changes, divisions, claims)
    recorded = {change.claim.row.id for change in changes if change.claim}
    unexpected += _odd_hosts(listings.values())
    unexpected += _odd_claims(claims, listings, recorded)
    return Report(
        changes=changes,
        without_profile=without_profile,
        waiting=[
            f"{_claim_line(claim, listings)}: {_why_it_waits(claim, listings)}"
            for claim in claims
            if claim.row.status == "pending" and claim.row.id not in recorded
        ],
        ownerless_divisions=[
            f"{_line(division.listing)}, of {owned[parent_id].name}"
            for parent_id, of_parent in divisions.items()
            for division in of_parent
            if not division.has_owner
        ],
        unexpected=unexpected,
    )


async def _ids_without_listing(db: AsyncSession) -> set[uuid.UUID]:
    """Rows in `events` for a platform or League Parent that its own table doesn't have."""

    return set(
        await db.scalars(
            select(Events.id).where(
                Events.hosting.is_(None),
                ~exists().where(LeagueParentEvents.id == Events.id),
                ~exists().where(WagerEvents.event_id == Events.id),
                ~exists().where(XpEvents.event_id == Events.id),
                or_(
                    Events.user_id.is_not(None),
                    exists().where(EventClaims.event_id == Events.id),
                ),
            )
        )
    )


async def _claims(db: AsyncSession) -> list[Claim]:
    rows = await db.execute(
        select(EventClaims, UsersParent)
        .join(UsersParent, UsersParent.id == EventClaims.account_id)
        .order_by(EventClaims.created_at, EventClaims.id)
    )
    return [Claim(claim, account) for claim, account in rows.tuples()]


async def _ids_to_look_at(claims: Collection[Claim], db: AsyncSession) -> set[uuid.UUID]:
    with_an_owner_or_host = await db.scalars(
        select(Events.id).where(
            Events.hosting.is_distinct_from("hosted"),
            or_(
                Events.user_id.is_not(None),
                Events.host_profile_id.is_not(None),
                Events.approved_claim_id.is_not(None),
            ),
        )
    )
    return {*with_an_owner_or_host, *(claim.row.event_id for claim in claims)}


async def _changes(
    owned: Mapping[uuid.UUID, ClaimedListing],
    claims: Collection[Claim],
    unexpected: list[str],
    db: AsyncSession,
) -> tuple[list[Change], list[str]]:
    """
    What to change by each listing's own claims alone, and the listings whose owner has no host profile.

    ::param unexpected gets a line for each listing that can't be settled without guessing
    """

    claims_by = _claims_to_record(claims)
    owners = await _owners({listing.event.user_id for listing in owned.values()}, db)
    changes: list[Change] = []
    without_profile: list[str] = []
    for event_id, listing in _by_name(owned):
        event = listing.event
        owner, host_profile = owners[event.user_id]
        if host_profile is None:
            without_profile.append(f"{_line(listing)}, owned by {owner.email}")
            continue
        if event.host_profile_id not in (None, host_profile.id):
            unexpected.append(f"{_line(listing)} shows a host that isn't its owner, {owner.email}")
            continue
        own = claims_by.get((event_id, owner.id), []) if event.approved_claim_id is None else []
        if len(own) > 1:
            unexpected.append(
                f"{_line(listing)}: its owner, {owner.email}, has {len(own)} claims on it that could "
                "be the approved one, so none is recorded"
            )
        claim = own[0] if len(own) == 1 else None
        gets_host = event.host_profile_id is None
        if gets_host or claim:
            changes.append(Change(listing, owner, host_profile, claim, gets_host))
    return changes, without_profile


def _claims_to_record(
    claims: Collection[Claim],
) -> Mapping[tuple[uuid.UUID, uuid.UUID], Sequence[Claim]]:
    """
    The claims that can be why their account owns the listing, by the listing and the account. Whoever
    approved one by hand may have marked it approved too, or only set the owner.
    """

    found: dict[tuple[uuid.UUID, uuid.UUID], list[Claim]] = defaultdict(list)
    for claim in claims:
        if claim.row.status in ("pending", "approved"):
            found[claim.row.event_id, claim.account.id].append(claim)
    return found


async def _owners(
    account_ids: Collection[uuid.UUID | None], db: AsyncSession
) -> Mapping[uuid.UUID | None, tuple[UsersParent, Profiles | None]]:
    rows = await db.execute(
        select(UsersParent, Profiles)
        .outerjoin(Profiles, and_(Profiles.account_id == UsersParent.id, Profiles.type == "host"))
        .where(UsersParent.id.in_(account_ids))
    )
    return {account.id: (account, profile) for account, profile in rows.tuples()}


def _with_parents_claims(
    changes: Sequence[Change],
    divisions: Mapping[uuid.UUID, Sequence[ClaimedDivision]],
    claims: Collection[Claim],
) -> list[Change]:
    """
    The changes, where a division made its League Parent's owner's by hand comes with the parent's claim.
    Only one without a host: the site sets that along with the owner, so the owner posted any other.
    """

    has_own_claim = _claims_to_record(claims)
    change_of = {change.listing.event.id: change for change in changes}
    parents = {
        division.listing.event.id: change_of[parent_id]
        for parent_id, of_parent in divisions.items()
        if parent_id in change_of
        for division in of_parent
    }

    def settled(change: Change) -> Change:
        event = change.listing.event
        parent = parents.get(event.id)
        if (
            parent is None
            or parent.owner.id != change.owner.id
            or not change.gets_host
            or event.approved_claim_id is not None
            or (event.id, change.owner.id) in has_own_claim
        ):
            return change
        return replace(change, claim=parent.claim)

    return [settled(change) for change in changes]


def _why_it_waits(claim: Claim, listings: Mapping[uuid.UUID, ClaimedListing]) -> str:
    listing = listings.get(claim.row.event_id)
    if listing is None:
        return "its listing is broken, see what's unexpected"
    event = listing.event
    if event.hosting == "hosted":
        return "the event is hosted by now, so reject it on the Claims tab"
    if event.user_id == claim.account.id:
        if event.approved_claim_id is not None:
            return "its claimant already owns it by another claim"
        return (
            "its claimant owns it, but it can't be recorded, for the reason given for the listing"
        )
    if is_cancelled(event):
        return "the event is cancelled by now, so reject it on the Claims tab"
    if event.user_id is not None:
        return "another account owns it, so reject it on the Claims tab, which tells its host why"
    return "nobody owns it, so review it on the Claims tab"


def _odd_hosts(listings: Collection[ClaimedListing]) -> list[str]:
    return [
        f"{_line(listing)} has no owner, but a host or an approved claim"
        for listing in listings
        if listing.event.hosting != "hosted"
        and listing.event.user_id is None
        and (listing.event.host_profile_id or listing.event.approved_claim_id)
    ]


def _odd_claims(
    claims: Collection[Claim],
    listings: Mapping[uuid.UUID, ClaimedListing],
    recorded: Collection[uuid.UUID],
) -> list[str]:
    odd: list[str] = []
    for claim in claims:
        listing = listings.get(claim.row.event_id)
        if claim.row.status == "pending" or claim.row.id in recorded or listing is None:
            continue
        line = _claim_line(claim, listings)
        if (
            claim.row.status == "approved"
            and listing.event.hosting != "hosted"
            and listing.event.user_id != claim.account.id
        ):
            odd.append(f"{line} is marked approved, but its claimant doesn't own it")
        if claim.row.reviewed_at is None:
            odd.append(
                f"{line} is {claim.row.status} with no review time, so its proof picture is never "
                "deleted"
            )
    return odd


# ---- writing it ---------------------------------------------------------------------------


async def write(changes: Sequence[Change], db: AsyncSession) -> None:
    # The order the site locks them in. The transaction is REPEATABLE READ, so locking a row that
    # changed since it was read fails, and nothing is written.
    for account_id in sorted({change.owner.id for change in changes}):
        await lock_account_if_any(account_id, db)
    await lock_listings([change.listing.event.id for change in changes], db)
    claims = {change.claim.row.id: change.claim.row for change in changes if change.claim}
    await db.execute(
        select(EventClaims.id)
        .where(EventClaims.id.in_(claims))
        .order_by(EventClaims.id)
        .with_for_update()
    )
    now = clock.now()
    for claim in claims.values():
        claim.status = "approved"
        # The 90 days its proof picture is kept count from this.
        claim.reviewed_at = claim.reviewed_at or now
        claim.review_note = claim.review_note or STAFF_NOTE
    for change in changes:
        event = change.listing.event
        await give_owner(
            [event],
            ClaimedOwner(
                account_id=change.owner.id,
                host_profile_id=change.host_profile.id,
                claim_id=change.claim.row.id if change.claim else event.approved_claim_id,
            ),
            db,
        )


# ---- printing it --------------------------------------------------------------------------


def _by_name(
    listings: Mapping[uuid.UUID, ClaimedListing],
) -> list[tuple[uuid.UUID, ClaimedListing]]:
    return sorted(listings.items(), key=lambda item: (item[1].name, item[0]))


def _line(listing: ClaimedListing) -> str:
    return f"{listing.name} ({listing.kind}, {listing.path or 'hosted'}, {listing.event.id})"


def _claim_line(claim: Claim, listings: Mapping[uuid.UUID, ClaimedListing]) -> str:
    listing = listings.get(claim.row.event_id)
    on = _line(listing) if listing else f"event {claim.row.event_id}"
    return f"claim {claim.row.id} by {claim.account.email} on {on}"


def _change_line(change: Change) -> str:
    event = change.listing.event
    done = [f"host becomes {change.host_profile.username}"] if change.gets_host else []
    if change.claim is None:
        if event.approved_claim_id is None:
            done.append("no claim recorded, so it can't be undone on the Claims tab")
    elif change.claim.row.event_id == event.id:
        done.append(f"{change.claim.row.status} claim {change.claim.row.id} recorded as approved")
    else:
        done.append(f"comes with its League Parent's claim {change.claim.row.id}")
    return f"{_line(change.listing)}, owned by {change.owner.email}: {'; '.join(done)}"


def print_report(report: Report) -> None:
    losing = [change for change in report.changes if change.loses_badge]
    for title, lines in (
        ("Changes", [_change_line(change) for change in report.changes]),
        ("Loses its Verified badge", [_line(change.listing) for change in losing]),
        (
            "Loses its Header Image too",
            [_line(change.listing) for change in losing if change.listing.shows_own_header],
        ),
        ("Left alone: the owner has no host profile", report.without_profile),
        ("Left alone: waiting claims", report.waiting),
        (
            "Left alone: divisions nobody owns, of a League Parent with an owner",
            report.ownerless_divisions,
        ),
        ("Left alone: unexpected, look at each", report.unexpected),
    ):
        print(f"\n{title}: {len(lines)}")
        for line in lines:
            print(f"  - {line}")


async def run(*, writes: bool) -> None:
    print(f"Database: {engine.url.database} on {engine.url.host}, as {engine.url.username}")
    try:
        async with AsyncSessionLocal.begin() as db:
            await db.connection(
                execution_options={
                    "isolation_level": "REPEATABLE READ",
                    "postgresql_readonly": not writes,
                }
            )
            report = await work_out(db)
            print_report(report)
            if writes:
                await write(report.changes, db)
    finally:
        await engine.dispose()
    if writes:
        print("\nWritten.")
    else:
        print("\nDry run: nothing was written. Add --write to write the changes.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument(
        "--write", action="store_true", help="write the changes, not only show them"
    )
    arguments = parser.parse_args()
    try:
        asyncio.run(run(writes=arguments.write))
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) not in CHANGED_MEANWHILE:
            raise
        print(
            "\nSomeone changed one of these while this ran. Nothing was written. Run it again.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
