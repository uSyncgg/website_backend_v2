from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import NotFound
from app.models.games import GameModes, Games, GameTitles
from app.models.host_data import Events, TournamentEvents
from app.models.users import Profiles
from app.schemas.events import TournamentOut
from app.services import event_lifecycle as lifecycle
from app.services.event_identity import team_size_label
from app.services.naming import profile_summary


async def listed_tournament_page(path: str, db: AsyncSession) -> TournamentOut:
    """
    What the API shows of a listed tournament. Scraped tournaments aren't events, so they have no
    page here.

    ::param path the tournament's path, without its leading "/"
    """

    row = (
        await db.execute(
            select(TournamentEvents, Events, Games.name, GameTitles.name, GameModes.name, Profiles)
            .join(Events, Events.id == TournamentEvents.event_id)
            .join(Games, Games.id == Events.game_id)
            .outerjoin(GameTitles, GameTitles.id == TournamentEvents.game_title_id)
            .outerjoin(GameModes, GameModes.id == TournamentEvents.game_mode_id)
            .outerjoin(Profiles, Profiles.id == Events.host_profile_id)
            .where(Events.path == f"/{path}")
        )
    ).first()
    if row is None:
        raise NotFound(f"Event not found: /{path}")
    tournament, event, game, game_title, game_mode, host = row
    return TournamentOut.model_validate(
        {
            "event_id": event.id,
            "name": event.name,
            "description": event.description,
            "host": profile_summary(host) if host else None,
            "game": game,
            "game_title": game_title,
            "game_mode": game_mode,
            "platform": tournament.platform,
            "team_size": team_size_label(event.team_size) if event.team_size else None,
            "best_of": tournament.best_of,
            "regions": tournament.regions,
            "skills": tournament.skills,
            "starts_at": event.starts_at,
            "entry_fee_cents": event.entry_fee_cents,
            "prize_cents": event.prize_cents,
            "prize_basis": event.prize_basis,
            "url": event.external_url,
            "header_img": event.header_img,
            "banner_img": event.banner_img,
            "verified": event.verified,
            "stage": lifecycle.listed_stage_of(event),
            "path": event.path,
        }
    )
