import itertools
import uuid
from typing import NamedTuple, TypedDict

from fastapi import HTTPException
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.brackets import BracketEvents, BracketMatches, BracketPlayoffSeeds, Brackets
from app.schemas.staff_passes import (
    StaffPlayoffBuild,
    StaffPlayoffCheckOut,
    StaffPlayoffGroup,
    StaffPlayoffPreviewOut,
    StaffPlayoffRematch,
)
from app.services import bracket_access as access
from app.services import bracket_engine as engine
from app.services import bracket_sync as bsync
from app.services import event_lifecycle as lifecycle
from app.services import event_permissions as permissions
from app.services import staff_changes

# Playoff seeding of a Groups + Double Elimination bracket (spec #159, ADR backend-0005): worked
# out from the final group standings, outside the bracket engine, and confirmed by whoever runs it.


class PlayoffTie(TypedDict):
    """
    Entrants the rules can't order. Whoever runs it may swap them among the seeds they hold in the
    proposal; nothing else may move.
    """

    # In proposal seed order: winners seed 1 first, then losers seed 1 first.
    entrants: list[str]
    # The group they tie in, or None for entrants of different groups level in their tier.
    group: str | None
    # The group place they tie for (a tie within a group: its shared place).
    place: int


class PlayoffProposal(TypedDict):
    # Seed 1 first.
    winners: list[str]
    losers: list[str]
    # Within groups first (in group order), then across groups (by place).
    ties: list[PlayoffTie]


class PlayoffRematch(TypedDict):
    """Two entrants of the same group who meet in winners round 1, the better seed first."""

    entrants: list[str]
    group: str


def propose(groups: list[engine.Group]) -> PlayoffProposal:
    """
    The proposed playoff seeding from finished groups. Every entrant but each group's bottom one
    goes to the winners bracket in placement tiers (every group's 1st, then every 2nd...), each
    tier ordered by record, then map diff, and same-group entrants kept apart in winners round 1
    where the tiers allow (strict order otherwise). The bottom entrants go to the losers bracket,
    ordered the same way. Tied entrants go in group order, and every tie is listed.
    """

    tiers = _tiers(groups)
    group_of = _group_of(groups)
    winners_tiers = [[row["id"] for row in tier] for _, tier in tiers[:-1]]
    winners = _kept_apart(winners_tiers, group_of) or [
        entrant for tier in winners_tiers for entrant in tier
    ]
    losers = [row["id"] for row in tiers[-1][1]] if tiers else []

    seed_order = {entrant: index for index, entrant in enumerate([*winners, *losers])}
    ties: list[PlayoffTie] = []
    for group in groups:
        tied = [row for row in group["standings"] if row["tied"]]
        for place, run in itertools.groupby(tied, key=lambda row: row["place"]):
            ties.append(
                {"entrants": [row["id"] for row in run], "group": group["name"], "place": place}
            )
    for place, tier in tiers:
        for _, run in itertools.groupby(tier, key=_strength):
            level = [row["id"] for row in run]
            if len(level) > 1:
                ties.append({"entrants": level, "group": None, "place": place})
    for tie in ties:
        tie["entrants"].sort(key=seed_order.__getitem__)
    return {"winners": winners, "losers": losers, "ties": ties}


def rematches(winners: list[str], groups: list[engine.Group]) -> list[PlayoffRematch]:
    """The winners round 1 matches of these winners seeds between entrants of the same group."""

    group_of = _group_of(groups)
    found: list[PlayoffRematch] = []
    for better, worse in _winners_round_1(len(winners)):
        first, second = winners[better - 1], winners[worse - 1]
        if group_of[first] == group_of[second]:
            found.append({"entrants": [first, second], "group": group_of[first]})
    return found


def _group_of(groups: list[engine.Group]) -> dict[str, str]:
    return {row["id"]: group["name"] for group in groups for row in group["standings"]}


def _winners_round_1(count: int) -> list[tuple[int, int]]:
    """
    The seeds meeting in each winners round 1 match of `count` winners, in match order and as
    engine.build_single_elim lays them out, leaving out byes.
    """

    if count < 2:
        return []
    placement = engine.seed_placement(1 << (count - 1).bit_length())
    return [
        (min(a, b), max(a, b))
        for a, b in zip(placement[::2], placement[1::2], strict=True)
        if a <= count and b <= count
    ]


def _tiers(groups: list[engine.Group]) -> list[tuple[int, list[engine.GroupStandingsRow]]]:
    """
    Each group place's entrants across groups, best first, with that place; the last tier holds
    every group's bottom entrant. Entrants level on record and map diff stay in group order.
    """

    size = max((len(group["standings"]) for group in groups), default=0)
    tiers: list[list[engine.GroupStandingsRow]] = [[] for _ in range(size)]
    for group in groups:
        rows = group["standings"]
        for place, row in enumerate(rows):
            tiers[size - 1 if place == len(rows) - 1 else place].append(row)
    return [(place, sorted(tier, key=_strength)) for place, tier in enumerate(tiers, 1) if tier]


def _strength(row: engine.GroupStandingsRow) -> tuple[int, int]:
    return (row["losses"] - row["wins"], -row["diff"])


# The most seedings _kept_apart tries before giving up. Every valid group stage needs only a
# handful per entrant; this is a guard, not a limit anyone should reach.
SEPARATION_BUDGET = 20000


def _kept_apart(tiers: list[list[str]], group_of: dict[str, str]) -> list[str] | None:
    """
    The winners seeds closest to strict order (earlier seeds keep their entrant first) in which
    no winners round 1 match is between two entrants of the same group. Entrants only move within
    their tier. None if there's no such seeding.
    """

    tier_at = [index for index, tier in enumerate(tiers) for _ in tier]
    count = len(tier_at)
    if count < 2:
        return None
    opponent: dict[int, int] = {}
    for better, worse in _winners_round_1(count):
        opponent[better], opponent[worse] = worse, better

    seeded: list[str] = []
    budget = SEPARATION_BUDGET

    def place(seed: int) -> bool:
        nonlocal budget
        if seed > count:
            return True
        rival = opponent.get(seed)
        for entrant in tiers[tier_at[seed - 1]]:
            if entrant in seeded:
                continue
            if (
                rival is not None
                and rival < seed
                and group_of[seeded[rival - 1]] == group_of[entrant]
            ):
                continue
            budget -= 1
            if budget < 0:
                return False
            seeded.append(entrant)
            if place(seed + 1):
                return True
            seeded.pop()
        return False

    return seeded if place(1) else None


async def playoff_preview(user_id: str, public_id: str, db: AsyncSession) -> StaffPlayoffPreviewOut:
    """
    The proposed playoff seeding of a listed LAN's Groups + Double Elimination bracket.

    ::param user_id the signed in account
    ::param public_id the bracket's hosted event public id
    ::param db the database session (read-only is fine)

    ::return the group standings, proposed seeds and ties, or 404 unless it's a listed LAN's
    bracket, 409 if it has no group stage, isn't published, has its playoff bracket built already
    or a group match has no result
    """

    groups = (await _finished_groups(user_id, public_id, "preview_playoff", db)).groups
    proposal = propose(groups)
    return StaffPlayoffPreviewOut.model_validate(
        {
            "groups": [
                StaffPlayoffGroup.model_validate(
                    {"name": group["name"], "standings": group["standings"]}
                )
                for group in groups
            ],
            "winners": proposal["winners"],
            "losers": proposal["losers"],
            "ties": proposal["ties"],
            "rematches": [
                StaffPlayoffRematch.model_validate(rematch)
                for rematch in rematches(proposal["winners"], groups)
            ],
        }
    )


async def check_playoff(
    user_id: str, public_id: str, body: StaffPlayoffBuild, db: AsyncSession
) -> StaffPlayoffCheckOut:
    """
    The winners round 1 group rematches the seeding being settled leads to, so the preview
    can warn before they confirm it. Builds nothing.

    ::param user_id the signed in account
    ::param public_id the bracket's hosted event public id
    ::param body the winners and losers seeds, the proposal's with tied entrants reordered
    ::param db the database session (read-only is fine)

    ::return the rematches, or 404 / 409 / 422 as build_playoff
    """

    groups = (await _finished_groups(user_id, public_id, "check_playoff", db)).groups
    winners, _ = _confirmed_seeds(groups, body)
    return StaffPlayoffCheckOut(
        rematches=[
            StaffPlayoffRematch.model_validate(rematch) for rematch in rematches(winners, groups)
        ]
    )


async def build_playoff(
    user_id: str, public_id: str, body: StaffPlayoffBuild, db: AsyncSession
) -> BracketEvents:
    """
    Builds a listed LAN's Groups + Double Elimination playoff bracket from the seeding that was
    confirmed: stores it (ADR backend-0005), then sync creates and links its matches.

    ::param user_id the signed in account
    ::param public_id the bracket's hosted event public id
    ::param body the winners and losers seeds, the proposal's with tied entrants reordered
    ::param db the database session; committed here

    ::return the event, or 404 / 409 as playoff_preview, and 422 if the seeds differ from the
    proposal anywhere but among tied entrants
    """

    acting, bracket, rows, groups = await _finished_groups(
        user_id, public_id, "build_playoff", db, lock=True
    )
    event = acting.event
    winners, losers = _confirmed_seeds(groups, body)
    db.add_all(
        BracketPlayoffSeeds(
            bracket_id=bracket.id, entry_id=uuid.UUID(entry_id), side=side, seed=seed
        )
        for side, seeds in (("winners", winners), ("losers", losers))
        for seed, entry_id in enumerate(seeds, start=1)
    )
    await db.flush()
    await bsync.sync(event, bracket, db, rows)
    bsync.link_matches(engine.match_links(bracket.format, len(winners), len(losers)), rows)
    await staff_changes.record_on_bracket(acting, "event_playoff_build", db)
    await db.commit()
    return event


async def reset_playoff(user_id: str, public_id: str, db: AsyncSession) -> BracketEvents:
    """
    Throws a listed LAN's Groups + Double Elimination playoff bracket away (its stored seeding and
    its matches) so a group result can be corrected and it can be built again.

    ::param user_id the signed in account
    ::param public_id the bracket's hosted event public id
    ::param db the database session; committed here

    ::return the event, or 404 / 409 as playoff_preview (bar the group results check), 409 if the
    playoff bracket isn't built or a playoff match has a result
    """

    acting, bracket, _ = await _group_stage_bracket(
        user_id, public_id, "reset_playoff", db, lock=True
    )
    event = acting.event
    if await bsync.playoff_seeds_of(bracket, db) is None:
        raise HTTPException(status_code=409, detail="The playoff bracket isn't built.")
    rows = await bsync.match_rows(bracket, db, lock=True)
    playoff_rows = [row for row in rows if row.stage != engine.GROUP_STAGE]
    if any(row.status == "complete" for row in playoff_rows):
        raise HTTPException(
            status_code=409,
            detail="A playoff match already has a result, so the playoff bracket can't be reset.",
        )
    # Unlink first: a deleted row's links are set null but their slots aren't (check constraint).
    for row in playoff_rows:
        row.next_match_id = row.next_slot = row.loser_next_match_id = row.loser_next_slot = None
    await db.flush()
    await db.execute(
        delete(BracketPlayoffSeeds).where(BracketPlayoffSeeds.bracket_id == bracket.id)
    )
    await bsync.sync(event, bracket, db, rows)
    await staff_changes.record_on_bracket(acting, "event_playoff_reset", db)
    await db.commit()
    return event


def _confirmed_seeds(
    groups: list[engine.Group], body: StaffPlayoffBuild
) -> tuple[list[str], list[str]]:
    """The submitted winners and losers seeds, or 422 unless only tied entrants moved."""

    winners = [str(entry_id) for entry_id in body.winners]
    losers = [str(entry_id) for entry_id in body.losers]
    if not _only_ties_moved(propose(groups), winners, losers):
        raise HTTPException(
            status_code=422,
            detail="Seed the playoff bracket as proposed: only tied entrants can swap places.",
        )
    return winners, losers


def _only_ties_moved(proposal: PlayoffProposal, winners: list[str], losers: list[str]) -> bool:
    """
    Whether (winners, losers) is the proposal with tied entrants reordered: ties sharing an
    entrant count as one, an untied entrant keeps its exact side and seed, and each tie's entrants
    fill exactly the seeds they hold in the proposal.
    """

    proposed = [
        *(("winners", entrant) for entrant in proposal["winners"]),
        *(("losers", entrant) for entrant in proposal["losers"]),
    ]
    submitted = [
        *(("winners", entrant) for entrant in winners),
        *(("losers", entrant) for entrant in losers),
    ]
    distinct = {entrant for _, entrant in submitted}
    if len(submitted) != len(proposed) or len(distinct) != len(submitted):
        return False
    tied_with = {entrant: {entrant} for _, entrant in proposed}
    for tie in proposal["ties"]:
        merged = set().union(*(tied_with[entrant] for entrant in tie["entrants"]))
        for entrant in merged:
            tied_with[entrant] = merged
    return all(
        side == wanted_side and entrant in tied_with[wanted]
        for (side, entrant), (wanted_side, wanted) in zip(submitted, proposed, strict=True)
    )


class FinishedGroupStage(NamedTuple):
    acting: permissions.ActingOn
    bracket: Brackets
    rows: list[BracketMatches]
    groups: list[engine.Group]


async def _finished_groups(
    user_id: str,
    public_id: str,
    action: lifecycle.BracketAction,
    db: AsyncSession,
    lock: bool = False,
) -> FinishedGroupStage:
    """
    The listed LAN bracket (row-locked when lock = True), its match rows and its groups, once
    every group match has a result and before its playoff bracket is built.
    """

    acting, bracket, group_count = await _group_stage_bracket(user_id, public_id, action, db, lock)
    if await bsync.playoff_seeds_of(bracket, db) is not None:
        raise HTTPException(status_code=409, detail="The playoff bracket is already built.")
    seeds = await bsync.seeds_of(bracket, db)
    rows = await bsync.match_rows(bracket, db, lock=lock)
    groups = bsync.build(bracket.format, seeds, rows, group_count).get("groups", [])
    if any(
        match["status"] != "complete"
        for group in groups
        for round_ in group["rounds"]
        for match in round_
    ):
        raise HTTPException(
            status_code=409,
            detail="The playoff bracket is seeded once every group match has a result.",
        )
    return FinishedGroupStage(acting, bracket, rows, groups)


async def _group_stage_bracket(
    user_id: str, public_id: str, action: lifecycle.BracketAction, db: AsyncSession, lock: bool
) -> tuple[permissions.ActingOn, Brackets, int]:
    """
    A listed LAN's published Groups + Double Elimination bracket (row-locked when lock = True)
    and its group count, or 404 / 409 as playoff_preview; the action's refusal unless the account
    may do it.
    """

    event = await access.event_by_public_id(public_id, db, lock=lock)
    if not access.is_listed_lan_bracket(event):
        raise HTTPException(status_code=404, detail="No listed LAN bracket has this id.")
    actor = await permissions.require_on(user_id, event, action, db)
    if not engine.has_group_stage(event.format) or event.group_count is None:
        raise HTTPException(status_code=409, detail="This bracket has no group stage.")
    acting = await permissions.require_on_bracket(actor, event, action, db, lock=False)
    return acting, lifecycle.bracket_for(action, acting.bracket), event.group_count
