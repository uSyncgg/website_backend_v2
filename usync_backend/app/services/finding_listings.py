from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import DomainError
from app.models.games import Games
from app.models.host_data import Events, LanEvents, LeagueEvents
from app.schemas.listing_edits import (
    FoundListingOut,
    FoundListingsOut,
    ListingToEditOut,
    OwnListingToEditOut,
)
from app.services import event_images
from app.services import event_lifecycle as lifecycle
from app.services import event_permissions as permissions
from app.services.event_dates import event_dates
from app.services.event_identity import EventAndBracket, path_of
from app.services.listing_values import listing_values, require_editable, type_in_form
from app.services.staff_passes import event_totals, get_pass_counts

# How uSync staff find any listed event, and what they and an event's owner see of one before they
# edit it (listed_editing).

MOST_FOUND = 50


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
    return await _to_edit(acting.target, db)


async def own_listing_to_edit(user_id: str, event_id: str, db: AsyncSession) -> OwnListingToEditOut:
    """
    listing_to_edit for the event's owner, refused as editing the event would be.

    ::param event_id the event's own id, or its bracket's public id
    """

    acting = await permissions.whole_event_for_action(
        user_id, event_id, permissions.editing_own_details, db, lock=False
    )
    listing = await _to_edit(acting.target, db)
    event = acting.target.event
    league = await db.get(LeagueEvents, event.id)
    return OwnListingToEditOut.model_validate(
        listing.model_dump()
        | {
            "league_parent_name": league.group if league else None,
            "between_seasons": lifecycle.between_seasons(event),
            "cant_move_start_reason": await _cant_move_start_reason(acting, db),
        }
    )


async def _cant_move_start_reason(
    acting: permissions.ActingOnWhole, db: AsyncSession
) -> str | None:
    try:
        await permissions.require_moving_start(acting, db)
    except DomainError as refusal:
        return refusal.message
    return None


async def _to_edit(target: EventAndBracket, db: AsyncSession) -> ListingToEditOut:
    event = target.event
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
        has_staff_built_bracket=target.bracket is not None,
        paid_passes=passes["total_paid"],
    )
