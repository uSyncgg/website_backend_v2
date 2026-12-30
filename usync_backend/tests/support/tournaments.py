"""The game tournaments are for, and ones from before that and the skill levels were fixed."""

import uuid
from typing import Any

from sqlalchemy import select, update

from app.core.db import AsyncSessionLocal
from app.models.games import Games
from app.models.host_data import Events, TournamentEvents

# With what a hosted event needs to be played on it.
CALL_OF_DUTY = {
    "game": "call_of_duty",
    "gameTitle": "black_ops_7",
    "gameMode": "hardpoint",
    "ruleset": "cdl",
}
ONLY_CALL_OF_DUTY = "Only Call of Duty tournaments can be posted for now."


def with_game(form: dict[str, Any]) -> dict[str, Any]:
    """The form, for Call of Duty unless it has a game of its own."""

    return form if "game" in form else CALL_OF_DUTY | form


async def make_older_tournament(event_id: str, *, game: str, skills: list[str]) -> None:
    """Gives a listed tournament a game and skill levels it can't be posted with any more."""

    async with AsyncSessionLocal.begin() as db:
        game_id = (await db.scalars(select(Games.id).where(Games.key == game))).one()
        event = Events.id == uuid.UUID(event_id)
        await db.execute(update(Events).where(event).values(game_id=game_id))
        await db.execute(
            update(TournamentEvents)
            .where(TournamentEvents.event_id == uuid.UUID(event_id))
            .values(game_title_id=None, game_mode_id=None, skills=skills)
        )
