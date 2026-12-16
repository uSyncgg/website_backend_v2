import uuid
from datetime import timedelta
from typing import TypedDict

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.models.brackets import (
    BracketEvents,
    BracketMatches,
    BracketPlayoffSeeds,
    Brackets,
    BracketSeeds,
    EventStandings,
    MatchReports,
)
from app.services import bracket_engine as engine

# Keeps an event's bracket_matches rows in step with the bracket engine.
#
# The rows hold the state: who's in each match, its status, and its result (the score columns
# and winner). The engine holds the rules: given the seeds and the decided results, which entrant
# sits in which match. After anything changes a result (players agreeing, a ruling, clearing a
# match), sync() rebuilds from the rows and writes back who now plays where - that's how a
# winner advances, and how a reverted winner is taken back out of the next match.
#
# Swiss rounds are paired once: stored rounds are handed back to the engine as fixed, so a later
# change to an earlier round only moves the standings.
#
# Once the bracket is complete, sync() also stores every entrant's final placement
# (event_standings). A later correction that changes them rewrites them, and reopening the
# bracket removes them. For an event with money, each change starts the 24-hour payout clock again
# (payout_due_at); the sweeper pays out once it runs out (app.services.payouts).

PAYOUT_DELAY = timedelta(hours=24)


class BracketProgress(TypedDict):
    done: int
    total: int


class StoredDetails(TypedDict):
    """
    What a match's stored row adds to it. A match without a row (a draft, or a Swiss round not
    paired yet) has no id, best of or times.
    """

    matchId: str | None
    bestOf: int | None
    readyAt: str | None
    completedAt: str | None
    locked: bool
    ruled: bool


class UndecidedMatchView(engine.UndecidedMatch, StoredDetails):
    pass


class UnplayedMatchView(engine.UnplayedMatch, StoredDetails):
    pass


class CompleteMatchView(engine.CompleteMatch, StoredDetails):
    pass


BuiltMatchView = UndecidedMatchView | UnplayedMatchView | CompleteMatchView


class BracketViewOf(engine.BracketOf[engine.MatchT, engine.GroupT]):
    """
    A built bracket as the API sends it, with every match's stored details filled in.
    """

    placements: list[str | None] | None
    progress: BracketProgress


# The API schema names these shapes after the aliases.
type GroupView = engine.GroupOf[BuiltMatchView]
type BracketView = BracketViewOf[BuiltMatchView, GroupView]


def _uuid(value: str | None) -> uuid.UUID | None:
    return uuid.UUID(value) if engine.is_entrant(value) else None


def _sid(value: uuid.UUID | None) -> str | None:
    return str(value) if value else None


async def seeds_of(bracket: Brackets, db: AsyncSession) -> list[str]:
    rows = (
        (
            await db.execute(
                select(BracketSeeds.entry_id)
                .where(BracketSeeds.bracket_id == bracket.id)
                .order_by(BracketSeeds.seed)
            )
        )
        .scalars()
        .all()
    )
    return [str(r) for r in rows]


async def playoff_seeds_of(bracket: Brackets, db: AsyncSession) -> engine.PlayoffSeeds | None:
    """
    A group stage's confirmed playoff seeding (ADR backend-0005), or None until staff build the
    playoff bracket.
    """

    rows = (
        await db.execute(
            select(BracketPlayoffSeeds.side, BracketPlayoffSeeds.entry_id)
            .where(BracketPlayoffSeeds.bracket_id == bracket.id)
            .order_by(BracketPlayoffSeeds.seed)
        )
    ).all()
    if not rows:
        return None
    return {
        "winners": [str(entry_id) for side, entry_id in rows if side == "winners"],
        "losers": [str(entry_id) for side, entry_id in rows if side == "losers"],
    }


async def match_rows(
    bracket: Brackets, db: AsyncSession, lock: bool = False
) -> list[BracketMatches]:
    query = (
        select(BracketMatches)
        .where(BracketMatches.bracket_id == bracket.id)
        .order_by(BracketMatches.round, BracketMatches.slot)
    )
    if lock:
        query = query.with_for_update()
    return list((await db.execute(query)).scalars().all())


def _results(rows: list[BracketMatches]) -> engine.Results:
    results: engine.Results = {}
    for r in rows:
        if r.status == "complete" and r.entry_a_id and r.entry_b_id and r.score_a is not None:
            if r.score_b is None:
                raise RuntimeError(f"Complete match {r.id} has only one score.")
            results[r.code] = {
                "a": str(r.entry_a_id),
                "b": str(r.entry_b_id),
                "scoreA": r.score_a,
                "scoreB": r.score_b,
                "forfeit": r.forfeit,
            }
    return results


def _fixed_swiss(rows: list[BracketMatches]) -> engine.FixedRounds:
    fixed: engine.FixedRounds = {}
    for r in sorted(rows, key=lambda r: (r.round, r.slot)):
        a = str(r.entry_a_id) if r.entry_a_id else None
        b = engine.BYE if r.code.endswith("bye") else (str(r.entry_b_id) if r.entry_b_id else None)
        fixed.setdefault(r.round, []).append((r.code, a, b))
    return fixed


def build(
    fmt: str,
    seeds: list[str],
    rows: list[BracketMatches] | None = None,
    group_count: int | None = None,
    playoff: engine.PlayoffSeeds | None = None,
) -> engine.BuiltBracket:
    rows = rows or []
    return engine.build_bracket(
        fmt,
        seeds,
        _results(rows),
        _fixed_swiss(rows) if fmt == "swiss" else None,
        group_count,
        playoff,
    )


def _best_of(event: BracketEvents, fmt: str, built: engine.BuiltBracket, m: engine.Match) -> int:
    if "group" in m:
        if event.group_best_of is None:
            raise RuntimeError(f"Event {event.id} has group matches but no group best of.")
        return event.group_best_of
    if event.final_best_of and engine.is_final_match(fmt, built, m):
        return event.final_best_of
    return event.best_of


def _is_placeholder(fmt: str, m: engine.Match) -> bool:
    # Swiss rounds not paired yet: no rows until they are.
    return fmt == "swiss" and m["a"] is None and m["b"] is None and m["status"] == "pending"


async def create_matches(
    event: BracketEvents, bracket: Brackets, db: AsyncSession
) -> list[BracketMatches]:
    """
    Publishing: one row per match the engine lays out, linked to where its winner and loser go.
    Returns the matches that are ready to play straight away.
    """

    seeds = await seeds_of(bracket, db)
    built = build(bracket.format, seeds, group_count=event.group_count)
    rows: dict[str, BracketMatches] = {}
    for m in engine.all_matches(built):
        if _is_placeholder(bracket.format, m) or m["id"] == "gf2":
            continue
        # Sides are filled in now, so a Swiss round reads back as already paired.
        rows[m["id"]] = BracketMatches(
            id=uuid.uuid4(),
            bracket_id=bracket.id,
            code=m["id"],
            stage=engine.match_stage(bracket.format, m),
            round=m["round"],
            slot=m["slot"],
            best_of=_best_of(event, bracket.format, built, m),
            status="pending",
            entry_a_id=_uuid(m["a"]),
            entry_b_id=_uuid(m["b"]),
        )
    db.add_all(rows.values())
    await db.flush()
    link_matches(engine.match_links(bracket.format, len(seeds)), list(rows.values()))
    await db.flush()
    return await sync(event, bracket, db)


def link_matches(links: dict[str, engine.MatchLinks], rows: list[BracketMatches]) -> None:
    """
    Points each row at the rows its winner and loser go to (engine.match_links), so a result
    can't be changed once the match it fed is played. Publishing links every row it creates;
    building a group stage's playoff bracket links the rows sync() creates for it.
    """

    by_code = {r.code: r for r in rows}
    for code, row in by_code.items():
        link = links.get(code)
        if not link:
            continue
        if link["next"] and link["next"][0] in by_code:
            row.next_match_id, row.next_slot = by_code[link["next"][0]].id, link["next"][1]
        if link["loser_next"] and link["loser_next"][0] in by_code:
            row.loser_next_match_id, row.loser_next_slot = (
                by_code[link["loser_next"][0]].id,
                link["loser_next"][1],
            )


async def sync(
    event: BracketEvents,
    bracket: Brackets,
    db: AsyncSession,
    rows: list[BracketMatches] | None = None,
) -> list[BracketMatches]:
    """
    Rebuilds the bracket from its rows and writes back who plays where. A match whose sides
    changed loses its stale result and reports; a match that just became playable gets ready_at
    (its start, for the no-show timer). New Swiss rounds and a grand final reset get rows when
    they come into being; a reset that's no longer needed is removed. Marks the bracket complete
    (or back to published) to match. Returns the matches that just became ready.
    """

    rows = rows if rows is not None else await match_rows(bracket, db)
    seeds = await seeds_of(bracket, db)
    playoff = await playoff_seeds_of(bracket, db)
    built = build(bracket.format, seeds, rows, event.group_count, playoff)
    by_code = {r.code: r for r in rows}
    now = clock.now()
    newly_ready: list[BracketMatches] = []
    seen = set()

    for m in engine.all_matches(built):
        if _is_placeholder(bracket.format, m):
            continue
        seen.add(m["id"])
        row = by_code.get(m["id"])
        if row is None:
            row = BracketMatches(
                id=uuid.uuid4(),
                bracket_id=bracket.id,
                code=m["id"],
                stage=engine.match_stage(bracket.format, m),
                round=m["round"],
                slot=m["slot"],
                best_of=_best_of(event, bracket.format, built, m),
                status="pending",
            )
            db.add(row)
            rows.append(row)
        a, b = _uuid(m["a"]), _uuid(m["b"])
        changed = (row.entry_a_id, row.entry_b_id) != (a, b)
        if changed:
            await db.execute(delete(MatchReports).where(MatchReports.match_id == row.id))
            row.entry_a_id, row.entry_b_id = a, b
        row.best_of = _best_of(event, bracket.format, built, m)
        row.status = m["status"]
        if m["status"] == "complete":
            row.completed_at = row.completed_at or now
        else:
            row.score_a = row.score_b = None
            row.forfeit = row.ruled = False
            row.completed_at = None
            row.winner_entry_id = _uuid(m.get("winner")) if m["status"] == "bye" else None
        if m["status"] == "ready":
            if changed or row.ready_at is None:
                row.ready_at = now
                newly_ready.append(row)
        else:
            row.ready_at = row.ready_at if m["status"] == "complete" else None
            if m["status"] != "complete":
                row.locked = False

    for row in list(rows):
        if row.code not in seen:
            await db.delete(row)
            rows.remove(row)

    if engine.is_complete(bracket.format, built):
        if bracket.status != "complete":
            bracket.status, bracket.completed_at = "complete", now
    elif bracket.status == "complete":
        bracket.status, bracket.completed_at = "published", None
    final = (
        engine.final_standings(bracket.format, seeds, built)
        if bracket.status == "complete"
        else None
    )
    await record_standings(event, final, db)
    await db.flush()
    return newly_ready


async def record_standings(
    event: BracketEvents, final: list[tuple[str, int]] | None, db: AsyncSession
) -> bool:
    """
    Stores the final placements (None = not decided: removes them). Does nothing if they haven't
    changed. When they change on an event with money, the payout is due 24 hours from now (or
    not at all while undecided). Returns whether anything changed.
    """

    wanted = {uuid.UUID(eid): placement for eid, placement in (final or [])}
    stored = {
        entry_id: placement
        for entry_id, placement in (
            await db.execute(
                select(EventStandings.entry_id, EventStandings.placement).where(
                    EventStandings.event_id == event.id
                )
            )
        ).all()
    }
    if wanted == stored:
        return False
    await db.execute(delete(EventStandings).where(EventStandings.event_id == event.id))
    db.add_all(
        [
            EventStandings(event_id=event.id, entry_id=entry_id, placement=placement)
            for entry_id, placement in wanted.items()
        ]
    )
    if event.prize_funding:
        event.payout_due_at = clock.now() + PAYOUT_DELAY if wanted else None
    await db.flush()
    return True


async def standings_of_event(
    event: BracketEvents, bracket: Brackets | None, db: AsyncSession
) -> list[tuple[uuid.UUID, int, int | None]]:
    """
    [(entry id, placement, prize cents)] best first, from event_standings. Brackets finished
    before standings were stored have no rows; theirs are worked out from the matches instead.
    """

    rows = (
        await db.execute(
            select(EventStandings.entry_id, EventStandings.placement, EventStandings.prize_cents)
            .where(EventStandings.event_id == event.id)
            .order_by(EventStandings.placement, EventStandings.entry_id)
        )
    ).all()
    if rows or bracket is None or bracket.status != "complete":
        return [tuple(r) for r in rows]
    seeds = await seeds_of(bracket, db)
    final = (
        engine.final_standings(
            bracket.format,
            seeds,
            build(
                bracket.format,
                seeds,
                await match_rows(bracket, db),
                event.group_count,
                await playoff_seeds_of(bracket, db),
            ),
        )
        or []
    )
    return [(uuid.UUID(eid), placement, None) for eid, placement in final]


def dependents(row: BracketMatches, rows: list[BracketMatches]) -> list[BracketMatches]:
    """
    The matches this match's result feeds: where its winner and loser went (and, for the grand
    final, the reset match).
    """

    ids = {row.next_match_id, row.loser_next_match_id} - {None}
    out = [r for r in rows if r.id in ids]
    if row.code == "gf1":
        out += [r for r in rows if r.code == "gf2" and r.bracket_id == row.bracket_id]
    return out


def _match_view(match: engine.Match, row: BracketMatches | None) -> BuiltMatchView:
    stored: StoredDetails = {
        "matchId": str(row.id) if row else None,
        "bestOf": row.best_of if row else None,
        "readyAt": row.ready_at.isoformat() if row and row.ready_at else None,
        "completedAt": row.completed_at.isoformat() if row and row.completed_at else None,
        "locked": bool(row and row.locked),
        "ruled": bool(row and row.ruled),
    }
    # The same for each, but mypy needs to know which of the three it is.
    if match["status"] == "complete":
        return {**match, **stored}
    if match["status"] == "bye" or match["status"] == "empty":
        return {**match, **stored}
    return {**match, **stored}


def built_with_rows(
    fmt: str,
    seeds: list[str],
    rows: list[BracketMatches],
    group_count: int | None = None,
    playoff: engine.PlayoffSeeds | None = None,
) -> BracketView:
    """
    The engine's bracket for the API, with each match's stored details laid over it (its row id,
    best of, start, lock and ruling) and the final placings. A draft (no rows) still shows its
    group assignment, uneven or not.
    """

    built = build(fmt, seeds, rows, group_count, playoff)
    by_code = {r.code: r for r in rows}

    def views(matches: list[engine.Match]) -> list[BuiltMatchView]:
        return [_match_view(match, by_code.get(match["id"])) for match in matches]

    done, total = engine.progress(built)
    view: BracketView = {
        "rounds": [views(round_) for round_ in built["rounds"]],
        "placements": engine.placements(fmt, built, seeds),
        "progress": {"done": done, "total": total},
    }
    if "groups" in built:
        view["groups"] = [
            {**group, "rounds": [views(round_) for round_ in group["rounds"]]}
            for group in built["groups"]
        ]
    if "losersRounds" in built:
        view["losersRounds"] = [views(round_) for round_ in built["losersRounds"]]
    if "grandFinal" in built:
        view["grandFinal"] = views(built["grandFinal"])
    if "champion" in built:
        view["champion"] = built["champion"]
    if "standings" in built:
        view["standings"] = built["standings"]
    return view
