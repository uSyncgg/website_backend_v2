from collections.abc import Sequence
from dataclasses import dataclass
from typing import TypedDict

from fastapi import HTTPException
from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import FieldProblems, InvalidFields
from app.models.brackets import BracketFormats
from app.models.games import GameModes, Games, GameTitleModes, GameTitles, Rulesets

# The lookup tables (games, titles, modes, rulesets, formats) as the event form and team form need them,
# plus resolving the keys a request sends into rows. These tables only change with a migration.


class TitleMeta(TypedDict):
    key: str
    name: str
    year: int | None
    modes: list[str]


class ModeMeta(TypedDict):
    key: str
    name: str


class RulesetMeta(TypedDict):
    key: str
    name: str
    url: str
    title: str | None


class GameMeta(TypedDict):
    key: str
    name: str
    titles: list[TitleMeta]
    modes: list[ModeMeta]
    rulesets: list[RulesetMeta]


class FormatMeta(TypedDict):
    key: str
    label: str
    description: str
    hasFinal: bool
    minEntrants: int


class BracketMeta(TypedDict):
    games: list[GameMeta]
    formats: list[FormatMeta]


@dataclass(frozen=True)
class PickedGame:
    """What an event is played on, each part checked against the others."""

    game: Games
    title: GameTitles | None
    mode: GameModes | None
    ruleset: Rulesets | None


async def bracket_meta(db: AsyncSession) -> BracketMeta:
    """
    Everything the event form offers: games with their titles, modes and rulesets (each title
    lists the modes it has; a ruleset's title is null when it's general), and the enabled formats
    hosts can use.
    """

    games = (await db.execute(select(Games).order_by(Games.sort_order, Games.name))).scalars().all()
    titles = (
        (
            await db.execute(
                select(GameTitles).order_by(
                    GameTitles.release_year.desc().nulls_last(), GameTitles.name
                )
            )
        )
        .scalars()
        .all()
    )
    modes = (await db.execute(select(GameModes).order_by(GameModes.name))).scalars().all()
    title_modes = (await db.execute(select(GameTitleModes))).scalars().all()
    rulesets = (
        (await db.execute(select(Rulesets).order_by(Rulesets.sort_order, Rulesets.name)))
        .scalars()
        .all()
    )
    formats = await format_options(db, include_listed_only=False)

    mode_keys = {m.id: m.key for m in modes}
    title_keys: dict[int | None, str] = {t.id: t.key for t in titles}
    by_title: dict[int, list[str]] = {}
    for tm in title_modes:
        by_title.setdefault(tm.title_id, []).append(mode_keys[tm.mode_id])

    return {
        "games": [
            {
                "key": g.key,
                "name": g.name,
                "titles": [
                    {
                        "key": t.key,
                        "name": t.name,
                        "year": t.release_year,
                        "modes": sorted(by_title.get(t.id, [])),
                    }
                    for t in titles
                    if t.game_id == g.id
                ],
                "modes": [{"key": m.key, "name": m.name} for m in modes if m.game_id == g.id],
                "rulesets": [
                    {
                        "key": r.key,
                        "name": r.name,
                        "url": r.url,
                        "title": title_keys.get(r.game_title_id),
                    }
                    for r in rulesets
                    if r.game_id == g.id
                ],
            }
            for g in games
        ],
        "formats": formats,
    }


async def format_options(db: AsyncSession, include_listed_only: bool) -> list[FormatMeta]:
    """
    The enabled formats in display order. Listed-only formats are left out unless
    include_listed_only is set: hosts never see them, uSync staff building a listed LAN bracket do.
    """

    query = select(BracketFormats).where(BracketFormats.enabled.is_(True))
    if not include_listed_only:
        query = query.where(BracketFormats.listed_only.is_(False))
    formats = (await db.execute(query.order_by(BracketFormats.sort_order))).scalars().all()
    return [
        {
            "key": f.key,
            "label": f.label,
            "description": f.description,
            "hasFinal": f.has_final,
            "minEntrants": f.min_entrants,
        }
        for f in formats
    ]


async def game_by_key(key: str | None, db: AsyncSession) -> Games:
    game = (await db.execute(select(Games).where(Games.key == key))).scalars().first()
    if not game:
        raise InvalidFields.one("game", "Pick one of the supported games.")
    return game


async def games_by_keys(keys: list[str], db: AsyncSession) -> list[Games]:
    games = (await db.execute(select(Games).where(Games.key.in_(keys)))).scalars().all()
    if len(games) != len(set(keys)):
        raise HTTPException(status_code=422, detail="Pick from the supported games.")
    return list(games)


async def resolve_game(
    game_key: str | None,
    title_key: str | None,
    mode_key: str | None,
    ruleset_key: str | None,
    db: AsyncSession,
) -> PickedGame:
    """
    What an event picked to play, checked against each other, with every problem reported at once:
    - the title has to belong to the game, and a game with titles needs one picked;
    - the mode has to belong to the game, and to the title when there is one; once a game has
      modes, picking one is required;
    - the ruleset has to be one resolve_ruleset offers.
    """

    game = await game_by_key(game_key, db)
    problems = FieldProblems()
    titles = await _titles_of(game, db)
    title = None
    with problems.gathering():
        title = _pick_title(game, titles, title_key)
    mode = None
    with problems.gathering():
        mode = await _pick_mode(game, title, mode_key, db, required=True)

    ruleset = None
    # Some rulesets belong to one title, so without the title a picked one can't be judged.
    title_unknown = bool(titles) and title is None
    if not (title_unknown and ruleset_key):
        with problems.gathering():
            ruleset = await resolve_ruleset(game, title, ruleset_key, db)
    problems.raise_if_any()
    return PickedGame(game, title, mode, ruleset)


async def resolve_listed_game(
    game_key: str | None, title_key: str | None, mode_key: str | None, db: AsyncSession
) -> PickedGame:
    """resolve_game for a listed tournament: its mode is optional, and it has no ruleset."""

    game = await game_by_key(game_key, db)
    problems = FieldProblems()
    title = None
    with problems.gathering():
        title = _pick_title(game, await _titles_of(game, db), title_key)
    with problems.gathering():
        mode = await _pick_mode(game, title, mode_key, db, required=False)
    problems.raise_if_any()
    return PickedGame(game, title, mode, ruleset=None)


async def _titles_of(game: Games, db: AsyncSession) -> Sequence[GameTitles]:
    return (await db.scalars(select(GameTitles).where(GameTitles.game_id == game.id))).all()


def _pick_title(
    game: Games, titles: Sequence[GameTitles], title_key: str | None
) -> GameTitles | None:
    if titles:
        title = next((title for title in titles if title.key == title_key), None)
        if not title:
            raise InvalidFields.one("gameTitle", f"Pick which {game.name} game.")
        return title
    if title_key:
        raise InvalidFields.one("gameTitle", f"{game.name} doesn't have titles to pick from.")
    return None


async def _pick_mode(
    game: Games, title: GameTitles | None, mode_key: str | None, db: AsyncSession, *, required: bool
) -> GameModes | None:
    if not (mode_key or required):
        return None
    modes = (await db.scalars(select(GameModes).where(GameModes.game_id == game.id))).all()
    if not modes:
        if mode_key:
            raise InvalidFields.one("gameMode", f"{game.name} doesn't have modes to pick from yet.")
        return None
    if title:
        title_mode_ids = set(
            await db.scalars(
                select(GameTitleModes.mode_id).where(GameTitleModes.title_id == title.id)
            )
        )
        modes = [mode for mode in modes if mode.id in title_mode_ids]
    mode = next((mode for mode in modes if mode.key == mode_key), None)
    if not mode:
        raise InvalidFields.one("gameMode", "Pick a game mode this game offers.")
    return mode


async def bracket_format(
    key: str | None, db: AsyncSession, *, offered_to_hosts: bool = False
) -> BracketFormats:
    """
    The enabled format with this key.

    ::param offered_to_hosts refuses listed-only formats too: only uSync staff may pick those
    """

    found = await db.get(BracketFormats, key) if key else None
    if not found or not found.enabled or (offered_to_hosts and found.listed_only):
        raise InvalidFields.one("format", "Pick one of the bracket formats offered.")
    return found


async def resolve_ruleset(
    game: Games, title: GameTitles | None, ruleset_key: str | None, db: AsyncSession
) -> Rulesets | None:
    """
    The ruleset an event picked, checked against its game and title. The rulesets on offer are
    the game's general ones plus the title's own; once there are any, picking one is required.
    """

    applies: ColumnElement[bool] = Rulesets.game_title_id.is_(None)
    if title:
        applies = applies | (Rulesets.game_title_id == title.id)
    offered = (
        (await db.execute(select(Rulesets).where(Rulesets.game_id == game.id).where(applies)))
        .scalars()
        .all()
    )
    if offered:
        ruleset = next((r for r in offered if r.key == ruleset_key), None)
        if not ruleset:
            raise InvalidFields.one("ruleset", "Pick one of the rulesets offered for this game.")
        return ruleset
    if ruleset_key:
        raise InvalidFields.one("ruleset", f"{game.name} doesn't have rulesets to pick from yet.")
    return None
