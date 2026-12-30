import uuid
from dataclasses import replace

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import AfterCommit, LoginClaims
from app.core.errors import FieldProblems, InvalidFields
from app.core.turns import take_turn
from app.models.games import Games
from app.models.host_data import Events, EventType, LanEvents
from app.schemas.addresses import PickedMatch
from app.schemas.form_reading import UNUSABLE_VALUE, ReadForm
from app.schemas.listing_edits import FoundListingOut, FoundListingsOut, ListingToEditOut
from app.schemas.staff_listings import PickedStaffListingFields, StaffListingForm
from app.services import (
    address_lookup,
    event_images,
    event_posting,
    lan_address,
    league_details,
    listed_publishing,
)
from app.services import event_lifecycle as lifecycle
from app.services import event_permissions as permissions
from app.services.address_lookup import STAFF_COUNTRIES, AddressMatch
from app.services.admin_audit import log_staff_action
from app.services.event_dates import event_dates
from app.services.event_identity import (
    EventAndBracket,
    PublishedEventView,
    path_of,
    published_view,
)
from app.services.event_lifecycle import ListedDates
from app.services.listed_lans import convention_clause
from app.services.listed_publishing import ListedDetails
from app.services.listing_values import listing_values, require_editable, type_in_form
from app.services.staff_passes import event_totals, get_pass_counts

# uSync staff posting a listed event in one request. It follows the rules of a host's
# (listed_publishing), and what only staff may or have to do is here. It has no owner and no host
# profile, so the real host can claim it (ADR backend-0007). Finding any listed event to edit
# (listed_editing) is here too.

MOST_FOUND = 50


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
    # So the same event sent twice at once, by one person or two, can't get past the check for
    # duplicates.
    await take_turn("posting listings", db)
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


async def find_listings(staff_id: str, name: str, db: AsyncSession) -> FoundListingsOut:
    """
    Listed events with this in their name, in any letter case, Past and Cancelled ones included.
    The latest to start come first, and one with no start before those.
    """

    await permissions.require_staff_action(staff_id, "find_listed_events", db)
    found = await db.execute(
        select(Events, Games.name, LanEvents.location)
        .outerjoin(Games, Games.id == Events.game_id)
        .outerjoin(LanEvents, LanEvents.event_id == Events.id)
        .where(Events.hosting == "listed", Events.name.icontains(name, autoescape=True))
        .order_by(Events.starts_at.desc().nulls_first(), Events.name, Events.id)
        .limit(MOST_FOUND)
    )
    return FoundListingsOut(
        events=[
            FoundListingOut(
                id=event.id,
                name=EventAndBracket(event, None).name,
                event_type=type_in_form(event),
                game=game,
                path=path_of(event),
                stage=lifecycle.listed_stage_of(event),
                date=None if lifecycle.between_seasons(event) else event_dates(event),
                location=location,
                has_owner=event.user_id is not None,
            )
            for event, game, location in found.tuples()
        ]
    )


async def listing_to_edit(staff_id: str, event_id: str, db: AsyncSession) -> ListingToEditOut:
    """
    What there is to edit of a listed event, and what to know before changing it.

    ::param event_id the event's own id, or its bracket's public id
    """

    acting = await permissions.whole_event_for_action(
        staff_id, event_id, "see_listed_details", db, lock=False
    )
    event = acting.target.event
    require_editable(event)
    values = await listing_values(event.id, db)
    images = event_images.own_images(event)
    passes = event_totals((await get_pass_counts([event.id], db))[event.id])
    return ListingToEditOut(
        name=values.name,
        description=values.description,
        starts_at=values.starts_at,
        end_date=values.end_date,
        timezone=values.timezone,
        game=values.game,
        team_size=values.team_size,
        external_url=values.external_url,
        entry_fee_cents=values.entry_fee_cents,
        prize_cents=values.prize_cents,
        prize_basis=values.prize_basis,
        details=values.details,
        fee_details=values.fee_details,
        verified=values.verified,
        seo_title=values.seo_title,
        seo_description=values.seo_description,
        address=values.address,
        city=values.city,
        state=values.state,
        location=values.location,
        matched_address=values.matched_address,
        game_title=values.game_title,
        game_mode=values.game_mode,
        platform=values.platform,
        best_of=values.best_of,
        regions=values.regions,
        skills=values.skills,
        seasons=values.seasons,
        season_text=values.season_text,
        start_date=values.start_date,
        region=values.region,
        league_type=values.league_type,
        league_parent=values.league_parent,
        banner_img=images.get("banner"),
        header_img=images.get("header"),
        id=event.id,
        event_type=type_in_form(event),
        path=path_of(event),
        stage=lifecycle.listed_stage_of(event),
        has_owner=event.user_id is not None,
        has_host=event.host_profile_id is not None,
        has_staff_built_bracket=acting.target.bracket is not None,
        paid_passes=passes["total_paid"],
    )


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
    if form.event_type is not None:
        listed_publishing.refuse_unfitting_fields(form.event_type, form, problems)
    with problems.gathering():
        _refuse_if_over(form)
    if not form.allow_duplicate:
        with problems.gathering():
            await _refuse_duplicate(form, db)
    problems.raise_if_any()
    return details


def _refuse_if_over(form: PickedStaffListingFields) -> None:
    if form.event_type == "league":
        _refuse_if_league_over(form)
        return
    timezone = lan_address.timezone_of(form)
    if form.end_date is None and form.event_type != "tournament":
        # Its last day is missing, which is already a problem.
        return
    if form.end_date is not None and timezone is None:
        return
    event_type: EventType = "tournament" if form.event_type == "tournament" else "lan"
    dates = ListedDates(event_type, form.starts_at, form.end_date, timezone)
    if lifecycle.is_over(dates, is_seasonal=False):
        raise InvalidFields.one(
            "endDate",
            "This event is already over."
            if form.end_date
            else "This tournament has already started. Add its last day if it isn't over yet.",
        )


def _refuse_if_league_over(form: PickedStaffListingFields) -> None:
    starts_at = league_details.starts_at(form.start_date, form.timezone)
    dates = ListedDates("league", starts_at, form.end_date, form.timezone)
    if not lifecycle.is_over(dates, is_seasonal=bool(form.seasons)):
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
    same_type_and_game = (
        convention_clause()
        if form.event_type == "convention"
        else and_(
            Events.event_type == form.event_type,
            Events.game_id.in_(select(Games.id).where(Games.key == form.game)),
        )
    )
    name = func.lower(func.btrim(form.name))
    found = (
        await db.execute(
            select(Events.name, Events.path)
            .where(
                same_type_and_game,
                func.lower(func.btrim(Events.name)) == name,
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
