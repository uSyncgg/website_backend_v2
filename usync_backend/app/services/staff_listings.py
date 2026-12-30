import uuid
from dataclasses import replace

from pydantic.alias_generators import to_snake
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import AfterCommit, LoginClaims
from app.core.errors import FieldProblems, InvalidFields
from app.models.games import Games
from app.models.host_data import Events
from app.schemas.addresses import PickedMatch
from app.schemas.event_drafts import DraftEventType
from app.schemas.form_reading import UNUSABLE_VALUE, ReadForm
from app.schemas.staff_listings import PickedStaffListingFields, StaffListingForm
from app.services import (
    address_lookup,
    event_posting,
    lan_address,
    league_details,
    listed_publishing,
)
from app.services import event_lifecycle as lifecycle
from app.services import event_permissions as permissions
from app.services.account_lock import lock_account
from app.services.address_lookup import STAFF_COUNTRIES, AddressMatch
from app.services.admin_audit import log_staff_action
from app.services.event_identity import PublishedEventView, published_view
from app.services.listed_publishing import ListedDetails

# uSync staff posting a listed event in one request. It follows the rules of a host's
# (listed_publishing), and what only staff may or have to do is here. It has no owner and no host
# profile, so the real host can claim it (ADR backend-0007).

_A_TYPE: dict[DraftEventType, str] = {
    "league": "A league",
    "lan": "A LAN",
    "tournament": "A tournament",
    "convention": "A convention",
}


async def search_addresses(staff_id: str, address: str, db: AsyncSession) -> list[AddressMatch]:
    """A host's search, which also finds Canadian addresses."""

    await permissions.require_staff_action(staff_id, "search_addresses_as_staff", db)
    # So no transaction stays open during the search.
    await db.commit()
    return await address_lookup.search(address, STAFF_COUNTRIES)


async def post_listing(
    staff: LoginClaims,
    sent: ReadForm[StaffListingForm],
    db: AsyncSession,
    after_commit: AfterCommit,
) -> PublishedEventView:
    """Creates the event a form describes, or refuses it with every problem at once. Audit logged."""

    await permissions.require_staff_action(staff["sub"], "post_unowned_event", db)
    # So no transaction stays open during the address lookup.
    await db.commit()
    problems = FieldProblems()
    form = await _with_picked_match(sent.fields_reporting(problems, UNUSABLE_VALUE), problems)
    # So sending the same event twice at once can't get past the check for duplicates.
    await lock_account(uuid.UUID(staff["sub"]), db)
    with problems.gathering():
        checked = await event_posting.check_facts(
            form, lambda: _check_details(form, db), event_posting.STAFF
        )
    problems.raise_if_any()
    facts = replace(
        listed_publishing.new_facts(uuid.uuid4(), form, checked),
        details=form.details or [],
        fee_details=form.fee_details or [],
        verified=form.verified or False,
        seo_title=form.seo_title or None,
        seo_description=form.seo_description or None,
    )
    posted = published_view(await listed_publishing.create(facts, checked.details, db))
    log_staff_action(
        db,
        staff,
        "event_post",
        {"event_id": str(posted["id"]), "event_name": facts.name, "path": posted["path"]},
    )
    await db.commit()
    after_commit.listing_caches.clear()
    return posted


async def _with_picked_match(
    form: StaffListingForm, problems: FieldProblems
) -> PickedStaffListingFields:
    match: PickedMatch | None = None
    if form.reference is not None:
        with problems.gathering():
            match = await lan_address.pick(form.reference, STAFF_COUNTRIES)
    return PickedStaffListingFields.model_validate(
        form.model_dump(exclude_unset=True) | {"address_match": match}
    )


async def _check_details(form: PickedStaffListingFields, db: AsyncSession) -> ListedDetails:
    problems = FieldProblems()
    with problems.gathering():
        details = await listed_publishing.check_details(
            form, db, fee_bullets=form.fee_details or []
        )
    _refuse_unfitting_fields(form, problems)
    with problems.gathering():
        _refuse_if_over(form)
    if not form.allow_duplicate:
        with problems.gathering():
            await _refuse_duplicate(form, db)
    problems.raise_if_any()
    return details


def _refuse_unfitting_fields(form: PickedStaffListingFields, problems: FieldProblems) -> None:
    """A Draft Event ignores these, as its type can change. Staff would only send one by mistake."""

    if form.event_type is None:
        return
    sent = form.model_dump(by_alias=True, exclude_none=True)
    for field in sorted(sent.keys() & listed_publishing.unfitting_fields(form.event_type)):
        words = to_snake(field).replace("_", " ")
        problems.add(field, f"{_A_TYPE[form.event_type]} has no {words}. Leave it out.")


def _refuse_if_over(form: PickedStaffListingFields) -> None:
    if form.event_type == "league":
        _refuse_if_league_over(form)
        return
    timezone = lan_address.timezone_of(form)
    if form.end_date is None and form.event_type != "tournament":
        # Its last day is missing, which is already a problem.
        return
    if form.starts_at is None or (form.end_date is not None and timezone is None):
        return
    # Not stored: the lifecycle module decides from an event's dates.
    dates = Events(starts_at=form.starts_at, end_date=form.end_date, timezone=timezone)
    if lifecycle.is_past_listed_event(dates):
        raise InvalidFields.one(
            "endDate",
            "This event is already over."
            if form.end_date
            else "This tournament has already started. Add its last day if it isn't over yet.",
        )


def _refuse_if_league_over(form: PickedStaffListingFields) -> None:
    # A Seasonal League is never over, and is_seasonal can't say so of one that isn't stored.
    if form.seasons:
        return
    dates = Events(
        event_type="league",
        starts_at=league_details.starts_at(form),
        end_date=form.end_date,
        timezone=form.timezone,
    )
    if not lifecycle.is_past_listed_event(dates):
        return
    if form.end_date is not None:
        raise InvalidFields.one("endDate", "This league is already over.")
    raise InvalidFields.one(
        "startDate", "This league is already over. If it isn't, add its last day or its seasons."
    )


async def _refuse_duplicate(form: PickedStaffListingFields, db: AsyncSession) -> None:
    """
    Refuses the name, game and type of an event that isn't past or cancelled. It reads the form
    rather than checked details, so it's reported even if something else is wrong.
    """

    if form.event_type is None or not form.name:
        return
    is_convention = form.event_type == "convention"
    same_game = (
        Events.game_id.is_(None)
        if is_convention
        else Events.game_id.in_(select(Games.id).where(Games.key == form.game))
    )
    name = func.lower(func.btrim(form.name))
    found = (
        await db.execute(
            select(Events.name, Events.path)
            .where(
                Events.event_type == ("lan" if is_convention else form.event_type),
                func.lower(func.btrim(Events.name)) == name,
                same_game,
                lifecycle.unfinished_clause(),
            )
            .order_by(Events.starts_at, Events.id)
            .limit(1)
        )
    ).first()
    if found is not None:
        raise InvalidFields.one(
            "allowDuplicate",
            f'"{found.name}" is already listed, at {found.path}. If this is a different event,'
            " confirm that the duplicate is intended.",
        )
