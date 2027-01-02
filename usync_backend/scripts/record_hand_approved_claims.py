"""
Records the Event Claims that were approved by editing the database, before uSync staff could review
them on the site. One-off, for the deploy of uSyncgg/home-repository#176: delete it afterwards.

Without --write it's a dry run, in a transaction the database itself keeps read-only. With it, the
same report comes first, and nothing is written until you type which database it's for.

How to run it on production, from usync_backend/, with production's settings in .env.prod:

    1. Migrate. The script needs a4e7c2d95b16, and fails without it.
       env -u SUPABASE_CONNECTION_URL PYTHON_DOTENV_DISABLED=1 \
           uv run --locked --env-file .env.prod alembic upgrade head
    2. uv run --locked python scripts/record_hand_approved_claims.py --env-file .env.prod
    3. Check the "Database" line, and go through the rest, above all what loses its badge.
    4. The same command with --write, before anyone reviews or undoes a claim on the Claims tab.

In step 1, uv lets a variable of your shell win over its --env-file, and Alembic takes what's missing
from .env. The start of the command stops both. The script reads the file itself: its settings win over
your shell's, and .env is never used. The new backend can already be running. Cached lists, such as the
verified events, catch up within an hour.

Every listed event, platform and League Parent with an owner but no host gets its owner's host
profile. The owner's claim on it, waiting or already marked approved, becomes the approved claim they
got it from. With no claim of its own, a division without a host comes with its owner's claim on its
League Parent. The site sets a host along with the owner, so someone gave them that one by hand. A
listing without either keeps no claim, as its owner may have posted it.

It leaves alone, and lists: owners without a host profile, every other waiting claim, divisions nobody
owns, divisions that may have come with their League Parent's claim but can't be settled, and whatever
it doesn't expect. Hosted events are never changed. It tells no host anything.

Running it again only does what wasn't possible before, such as for an owner who has made a host
profile since, or a League Parent whose claims are sorted out.
"""

import argparse
import asyncio
import os
import re
import sys
import uuid
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import URL, and_, exists, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DATABASE_SETTING = "ASYNC_SUPABASE_CONNECTION_URL"


def arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument(
        "--env-file", type=Path, required=True, help="the settings of the database it's for"
    )
    parser.add_argument(
        "--write", action="store_true", help="write the changes, once you confirm the database"
    )
    return parser.parse_args()


def use_settings(env_file: Path) -> None:
    """Makes the app use this file's settings, whatever the shell or .env says."""

    if not env_file.is_file():
        sys.exit(f"There's no file {env_file}.")
    settings = {name: value for name, value in dotenv_values(env_file).items() if value}
    if DATABASE_SETTING not in settings:
        sys.exit(f"{env_file} has no {DATABASE_SETTING}, so there's no telling which database.")
    os.environ.update(settings)
    # Or importing the app fills in what the file leaves out from .env.
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"


# The app reads its settings when it's imported.
if __name__ == "__main__":
    use_settings(arguments().env_file)

from app.core import clock
from app.core.db import AsyncSessionLocal, engine
from app.models.event_claims import EventClaims
from app.models.host_data import Events, LeagueEvents, LeagueParentEvents, WagerEvents, XpEvents
from app.models.users import Profiles, UsersParent
from app.services.account_lock import lock_account_if_any
from app.services.claimed_listings import ClaimedListing, claimed_listings
from app.services.event_identity import ClaimedOwner, give_owner, lock_listings
from app.services.event_lifecycle import is_cancelled

STAFF_NOTE = "Approved by hand, before uSync staff reviewed claims on the site."
# What Postgres answers when someone changed a row since this transaction began, or a deadlock.
CHANGED_MEANWHILE = ("40001", "40P01")


class NotConfirmedError(Exception):
    """Says why nothing is written."""


@dataclass(frozen=True)
class Account:
    """::param host_profile None if they have none"""

    row: UsersParent
    host_profile: Profiles | None

    @property
    def shown(self) -> str:
        return self.host_profile.username if self.host_profile else f"account {self.row.id}"


# By id. Looked up by an event's owner, whose column can be empty.
type Accounts = Mapping[uuid.UUID | None, Account]


@dataclass(frozen=True)
class Claim:
    row: EventClaims
    account: Account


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

    @property
    def gains_badge(self) -> bool:
        return self.gets_host and not self.listing.is_verified and self.owner.verified

    @property
    def gains_header_image(self) -> bool:
        # A platform or League Parent shows its own whether or not it's verified.
        is_event = self.listing.event.hosting is not None
        return self.gains_badge and is_event and "header" in self.listing.own_images


@dataclass(frozen=True)
class Report:
    """What to change, and for everything left alone, a line that says why."""

    changes: Sequence[Change]
    without_profile: Sequence[str]
    waiting: Sequence[str]
    ownerless_divisions: Sequence[str]
    unsettled_divisions: Sequence[str]
    unexpected: Sequence[str]


# ---- working out what to do ---------------------------------------------------------------


async def work_out(db: AsyncSession) -> Report:
    broken = await _ids_without_listing(db)
    accounts = await _accounts(db)
    claims = await _claims(accounts, db)
    parent_of = await _parent_of_each_division(db)
    event_ids = {*await _ids_to_look_at(claims, db), *parent_of} - broken
    listings = await claimed_listings(event_ids, db)
    owned = {
        event_id: listing
        for event_id, listing in listings.items()
        if listing.event.hosting != "hosted" and listing.event.user_id is not None
    }
    settled = _settle(owned, parent_of, claims, accounts)
    recorded = {change.claim.row.id for change in settled.changes if change.claim}
    return Report(
        changes=settled.changes,
        without_profile=settled.without_profile,
        waiting=[
            f"{_claim_line(claim, listings)}: {_why_it_waits(claim, listings)}"
            for claim in claims
            if claim.row.status == "pending" and claim.row.id not in recorded
        ],
        ownerless_divisions=[
            f"{_line(listing)}, of {owned[parent_of[event_id]].name}"
            for event_id, listing in _by_name(listings)
            if parent_of.get(event_id) in owned
            and listing.event.user_id is None
            # It can't be claimed any more.
            and not is_cancelled(listing.event)
        ],
        unsettled_divisions=settled.divisions,
        unexpected=[
            *(
                f"event {event_id} has an owner or a claim, but no platform or League Parent goes "
                "with it"
                for event_id in sorted(broken)
            ),
            *settled.unexpected,
            *_odd_hosts(listings.values()),
            *_odd_claims(claims, listings, recorded),
        ],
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


async def _accounts(db: AsyncSession) -> Accounts:
    """Every account that owns or claims something."""

    rows = await db.execute(
        select(UsersParent, Profiles)
        .outerjoin(Profiles, and_(Profiles.account_id == UsersParent.id, Profiles.type == "host"))
        .where(
            or_(
                exists().where(Events.user_id == UsersParent.id),
                exists().where(EventClaims.account_id == UsersParent.id),
            )
        )
    )
    accounts: dict[uuid.UUID | None, Account] = {}
    for account, profile in rows.tuples():
        accounts[account.id] = Account(account, profile)
    return accounts


async def _claims(accounts: Accounts, db: AsyncSession) -> list[Claim]:
    rows = await db.scalars(select(EventClaims).order_by(EventClaims.created_at, EventClaims.id))
    return [Claim(claim, accounts[claim.account_id]) for claim in rows]


async def _parent_of_each_division(db: AsyncSession) -> Mapping[uuid.UUID, uuid.UUID]:
    """
    By their ids. Cancelled divisions too, unlike claimed_divisions.divisions_of: undoing a claim takes
    those back as well.
    """

    rows = await db.execute(
        select(LeagueEvents.event_id, LeagueParentEvents.id)
        .join(LeagueParentEvents, LeagueParentEvents.name == LeagueEvents.group)
        .join(Events, Events.id == LeagueEvents.event_id)
        .where(Events.hosting == "listed")
    )
    return dict(rows.tuples().all())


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


@dataclass
class Settled:
    """What's found out about the listings with an owner: what to change, and lines about the rest."""

    changes: list[Change] = field(default_factory=list)
    without_profile: list[str] = field(default_factory=list)
    divisions: list[str] = field(default_factory=list)
    unexpected: list[str] = field(default_factory=list)


def _settle(
    owned: Mapping[uuid.UUID, ClaimedListing],
    parent_of: Mapping[uuid.UUID, uuid.UUID],
    claims: Collection[Claim],
    accounts: Accounts,
) -> Settled:
    settled = Settled()
    # The approved claim each owner got their listing from, recorded already or by this. None if they
    # have no claim on it. Without the listings where that can't be told.
    claim_on = _own_claims(owned, claims, accounts, settled)
    for event_id, listing in _by_name(owned):
        event = listing.event
        owner = accounts[event.user_id]
        if owner.host_profile is None or event.host_profile_id not in (None, owner.host_profile.id):
            continue
        parent = _parent_with_same_owner(listing, owned, parent_of)
        gets_host = event.host_profile_id is None
        if event_id not in claim_on:
            # With a host, a later run couldn't tell that someone gave them the division by hand.
            if gets_host and parent is None:
                settled.changes.append(Change(listing, owner.row, owner.host_profile, None, True))
            continue
        claim = claim_on[event_id]
        if claim is None and parent is not None:
            if parent.event.id not in claim_on:
                if gets_host:
                    settled.divisions.append(
                        f"{_line(listing)}: gets its host once {_line(parent)} is settled, see what's "
                        "unexpected"
                    )
                continue
            claim = claim_on[parent.event.id]
            if claim is not None and not gets_host:
                settled.divisions.append(
                    f"{_line(listing)}: its owner may have posted it, so it doesn't come with their "
                    f"claim {claim.row.id} on {parent.name}, and undoing that leaves it theirs"
                )
                continue
        is_new = claim is not None and event.approved_claim_id is None
        if gets_host or is_new:
            settled.changes.append(
                Change(listing, owner.row, owner.host_profile, claim if is_new else None, gets_host)
            )
    return settled


def _parent_with_same_owner(
    listing: ClaimedListing,
    owned: Mapping[uuid.UUID, ClaimedListing],
    parent_of: Mapping[uuid.UUID, uuid.UUID],
) -> ClaimedListing | None:
    parent_id = parent_of.get(listing.event.id)
    parent = owned.get(parent_id) if parent_id else None
    return parent if parent and parent.event.user_id == listing.event.user_id else None


def _own_claims(
    owned: Mapping[uuid.UUID, ClaimedListing],
    claims: Collection[Claim],
    accounts: Accounts,
    settled: Settled,
) -> Mapping[uuid.UUID, Claim | None]:
    """::param settled gets a line for each listing that's left out"""

    by_id = {claim.row.id: claim for claim in claims}
    to_record = _claims_to_record(claims)
    found: dict[uuid.UUID, Claim | None] = {}
    for event_id, listing in _by_name(owned):
        event = listing.event
        owner = accounts[event.user_id]
        own = to_record.get((event_id, owner.row.id), [])
        if event.host_profile_id is not None and (
            owner.host_profile is None or event.host_profile_id != owner.host_profile.id
        ):
            settled.unexpected.append(
                f"{_line(listing)} shows a host that isn't its owner, {owner.shown}"
            )
        elif owner.host_profile is None:
            settled.without_profile.append(f"{_line(listing)}, owned by {owner.row.email}")
        elif event.approved_claim_id is not None:
            approved = by_id[event.approved_claim_id]
            if approved.account.row.id == owner.row.id:
                found[event_id] = approved
            else:
                settled.unexpected.append(
                    f"{_line(listing)}: its approved claim {approved.row.id} isn't of its owner, "
                    f"{owner.shown}"
                )
        elif len(own) > 1:
            settled.unexpected.append(
                f"{_line(listing)}: its owner, {owner.shown}, has {len(own)} claims on it that could "
                "be the approved one, so none is recorded"
            )
        else:
            found[event_id] = own[0] if own else None
    return found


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
            found[claim.row.event_id, claim.account.row.id].append(claim)
    return found


def _why_it_waits(claim: Claim, listings: Mapping[uuid.UUID, ClaimedListing]) -> str:
    listing = listings.get(claim.row.event_id)
    if listing is None:
        return "its listing is broken, see what's unexpected"
    event = listing.event
    if event.hosting == "hosted":
        return "the event is hosted by now, so reject it on the Claims tab"
    if event.user_id == claim.account.row.id:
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
            and listing.event.user_id != claim.account.row.id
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
    return f"claim {claim.row.id} by {claim.account.shown} on {on}"


def _change_line(change: Change) -> str:
    event = change.listing.event
    done = ["gets its owner as its host"] if change.gets_host else []
    if change.claim is None:
        if event.approved_claim_id is None:
            done.append("no claim recorded, so it can't be undone on the Claims tab")
    elif change.claim.row.event_id == event.id:
        done.append(f"{change.claim.row.status} claim {change.claim.row.id} recorded as approved")
    else:
        done.append(f"comes with its League Parent's claim {change.claim.row.id}")
    return f"{_line(change.listing)}, owned by {change.host_profile.username}: {'; '.join(done)}"


def print_report(report: Report) -> None:
    losing = [change for change in report.changes if change.loses_badge]
    gaining = [change for change in report.changes if change.gains_badge]
    for title, lines in (
        ("Changes", [_change_line(change) for change in report.changes]),
        ("Loses its Verified badge", [_line(change.listing) for change in losing]),
        (
            "Loses its Header Image too",
            [_line(change.listing) for change in losing if change.listing.shows_own_header],
        ),
        ("Gains a Verified badge", [_line(change.listing) for change in gaining]),
        (
            "Shows its own Header Image from now on",
            [_line(change.listing) for change in gaining if change.gains_header_image],
        ),
        ("Left alone: the owner has no host profile", report.without_profile),
        ("Left alone: waiting claims", report.waiting),
        (
            "Left alone: divisions nobody owns, of a League Parent with an owner",
            report.ownerless_divisions,
        ),
        (
            "Left alone: divisions that may have come with their League Parent's claim",
            report.unsettled_divisions,
        ),
        ("Left alone: unexpected, look at each", report.unexpected),
    ):
        print(f"\n{title}: {len(lines)}")
        for line in lines:
            print(f"  - {line}")


# ---- running it ---------------------------------------------------------------------------


def names_the_database(typed: str, url: URL) -> bool:
    """
    Whether it's the username, or the ref of the Supabase project. Every project's direct connection has
    the same username, postgres, so only the ref will do for one.
    """

    username = url.username or ""
    _, _, ref = username.partition(".")
    direct = re.fullmatch(r"db\.([a-z0-9]+)\.supabase\.(co|com)", url.host or "")
    names = {direct[1]} if direct else {username, ref}
    return typed.strip() in names - {""}


def confirm_database() -> None:
    if not sys.stdin.isatty():
        raise NotConfirmedError("Writing needs a terminal, to confirm the database in.")
    print('\nTo write these changes, type the username or project ref on the "Database" line.')
    try:
        typed = input("> ")
    except EOFError:
        typed = ""
    if not names_the_database(typed, engine.url):
        raise NotConfirmedError("That isn't this database.")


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
            if writes and report.changes:
                # In the same transaction, so what's written is what was read here.
                confirm_database()
                await write(report.changes, db)
    finally:
        await engine.dispose()
    if not report.changes:
        print("\nThere's nothing to write.")
    elif writes:
        print("\nWritten.")
    else:
        print("\nDry run: nothing was written. Add --write to write the changes.")


def main() -> int:
    try:
        asyncio.run(run(writes=arguments().write))
    except NotConfirmedError as refused:
        print(f"\n{refused} Nothing was written.", file=sys.stderr)
        return 1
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
