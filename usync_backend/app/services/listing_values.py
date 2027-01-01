import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import Conflict
from app.models.admin import ActionDetails
from app.models.games import GameModes, Games, GameTitles
from app.models.host_data import (
    Events,
    EventType,
    LanEvents,
    LeagueEvents,
    LeagueParentEvents,
    TournamentEvents,
)
from app.schemas.event_drafts import DraftEventType
from app.schemas.listing_edits import ListingValues
from app.services.event_dates import first_day
from app.services.event_identity import team_size_of
from app.services.lan_address import entered_place
from app.services.league_parents import league_type_of
from app.services.listed_lans import is_convention
from app.services.listed_leagues import in_year_order

# A listed event as its form would have it now: what an edit starts from (listed_editing), what the
# audit log says of it before and after, and what its owner and uSync staff see before they edit it
# (finding_listings). search_text compares them too, of hosted events as well.

_FORM_TYPES: dict[EventType, DraftEventType] = {
    "league": "league",
    "lan": "lan",
    "tournament": "tournament",
}


def type_in_form(event: Events) -> DraftEventType:
    """An event's type as its form names it, which tells a convention from a LAN."""

    return "convention" if is_convention(event) else _FORM_TYPES[event.event_type]


def require_editable(event: Events) -> None:
    """Refuses an event that isn't edited as a listed one."""

    if event.hosting != "listed":
        raise Conflict("uSync hosts this event, so it isn't edited as a listed one.")


async def listing_values(event_id: uuid.UUID, db: AsyncSession) -> ListingValues:
    """
    ::param event_id read again, with what this session has flushed. A hosted event's settings are on
        its bracket, so this has only its shared facts and its address
    """

    event, is_verified, game, title, mode, lan, tournament, league, league_parent = (
        (
            await db.execute(
                select(
                    Events,
                    Events.is_verified,
                    Games.key,
                    GameTitles.key,
                    GameModes.key,
                    LanEvents,
                    TournamentEvents,
                    LeagueEvents,
                    LeagueParentEvents.id,
                )
                .outerjoin(Games, Games.id == Events.game_id)
                .outerjoin(LanEvents, LanEvents.event_id == Events.id)
                .outerjoin(TournamentEvents, TournamentEvents.event_id == Events.id)
                .outerjoin(GameTitles, GameTitles.id == TournamentEvents.game_title_id)
                .outerjoin(GameModes, GameModes.id == TournamentEvents.game_mode_id)
                .outerjoin(LeagueEvents, LeagueEvents.event_id == Events.id)
                .outerjoin(LeagueParentEvents, LeagueParentEvents.name == LeagueEvents.group)
                .where(Events.id == event_id)
                .execution_options(populate_existing=True)
            )
        )
        .tuples()
        .one()
    )
    # An outer join gives None for these, which their types don't say.
    own_lan: LanEvents | None = lan
    own_tournament: TournamentEvents | None = tournament
    own_league: LeagueEvents | None = league
    place = entered_place(own_lan) if own_lan else None
    team_size = team_size_of(event)
    if own_league and team_size is None:
        team_size = own_league.team_size or None
    return ListingValues(
        name=event.name,
        description=event.description,
        starts_at=None if own_league else event.starts_at,
        end_date=event.end_date,
        timezone=event.timezone,
        game=game,
        team_size=team_size,
        external_url=event.external_url,
        entry_fee_cents=event.entry_fee_cents,
        prize_cents=event.prize_cents,
        prize_basis=event.prize_basis,
        details=event.details,
        fee_details=event.fee_details,
        verified=is_verified,
        seo_title=event.seo_title,
        seo_description=event.seo_description,
        address=place["address"] if place else None,
        city=place["city"] if place else None,
        state=place["state"] if place else None,
        location=own_lan.location if own_lan else None,
        matched_address=own_lan.matched_address if own_lan else None,
        game_title=title,
        game_mode=mode,
        platform=own_tournament.platform if own_tournament else None,
        best_of=own_tournament.best_of if own_tournament else None,
        regions=own_tournament.regions if own_tournament else [],
        skills=own_tournament.skills if own_tournament else [],
        seasons=in_year_order(own_league.seasons) if own_league else [],
        season_text=own_league.seasonality if own_league else None,
        start_date=first_day(event) if own_league else None,
        region=own_league.region if own_league else None,
        league_type=league_type_of(own_league) if own_league else None,
        league_parent=league_parent,
    )


def as_record(values: ListingValues) -> ActionDetails:
    """The values as the audit log says them."""

    fields: dict[str, object] = values.model_dump(mode="json")
    return {field: _recorded(value) for field, value in fields.items()}


def _recorded(value: object) -> str | int | None:
    if isinstance(value, list):
        return "; ".join(map(str, value))
    return value if value is None or isinstance(value, int) else str(value)
