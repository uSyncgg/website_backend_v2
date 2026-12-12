import uuid
from typing import TypedDict

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.brackets import BracketEvents, Brackets
from app.schemas.staff_passes import StaffPlayoffGroup, StaffPlayoffPreviewOut
from app.services import bracket_engine as engine
from app.services import bracket_sync as bsync

# Playoff seeding of a Groups + Double Elimination bracket (spec #159, ADR backend-0005): worked
# out from the final group standings, outside the bracket engine, and confirmed by staff.


class PlayoffProposal(TypedDict):
    # Seed 1 first.
    winners: list[str]
    losers: list[str]


def propose(groups: list[engine.Group]) -> PlayoffProposal:
    """
    The proposed playoff seeding from finished groups. Every entrant but each group's bottom one
    goes to the winners bracket in placement tiers (every group's 1st, then every 2nd...), each
    tier ordered by record, then map diff. The bottom entrants go to the losers bracket, ordered
    the same way.
    """

    tiers = _tiers(groups)
    return {
        "winners": [row["id"] for tier in tiers[:-1] for row in tier],
        "losers": [row["id"] for row in tiers[-1]] if tiers else [],
    }


def _tiers(groups: list[engine.Group]) -> list[list[engine.GroupStandingsRow]]:
    """
    Each group place's entrants across groups, best first; the last tier holds every group's
    bottom entrant. Entrants level on record and map diff stay in group order.
    """

    size = max((len(g["standings"]) for g in groups), default=0)
    tiers: list[list[engine.GroupStandingsRow]] = [[] for _ in range(size)]
    for group in groups:
        rows = group["standings"]
        for place, row in enumerate(rows):
            tiers[size - 1 if place == len(rows) - 1 else place].append(row)
    return [sorted(tier, key=_strength) for tier in tiers if tier]


def _strength(row: engine.GroupStandingsRow) -> tuple[int, int]:
    return (row["losses"] - row["wins"], -row["diff"])


async def playoff_preview(lan_id: uuid.UUID, db: AsyncSession) -> StaffPlayoffPreviewOut:
    """
    The proposed playoff seeding of a listed LAN's Groups + Double Elimination bracket.

    ::param lan_id the listed LAN's event id
    ::param db the database session (read-only is fine)

    ::return the group standings, proposed seeds and ties, or 404 if the LAN has no bracket, 409
    if it has no group stage, isn't published or a group match has no result
    """

    groups = await _finished_groups(lan_id, db)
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
            "ties": [],
        }
    )


async def _finished_groups(lan_id: uuid.UUID, db: AsyncSession) -> list[engine.Group]:
    """The bracket's groups, once every group match has a result."""

    event = await db.scalar(select(BracketEvents).where(BracketEvents.listed_lan_id == lan_id))
    if event is None:
        raise HTTPException(status_code=404, detail="This listed LAN has no bracket.")
    if not engine.has_group_stage(event.format) or event.group_count is None:
        raise HTTPException(status_code=409, detail="This bracket has no group stage.")
    bracket = await db.scalar(select(Brackets).where(Brackets.event_id == event.id))
    if bracket is None or bracket.status == "draft":
        raise HTTPException(
            status_code=409, detail="Publish the bracket and play the group stage first."
        )
    seeds = await bsync.seeds_of(bracket, db)
    rows = await bsync.match_rows(bracket, db)
    groups = bsync.build(bracket.format, seeds, rows, event.group_count).get("groups", [])
    if any(m["status"] != "complete" for g in groups for r in g["rounds"] for m in r):
        raise HTTPException(
            status_code=409,
            detail="The playoff bracket is seeded once every group match has a result.",
        )
    return groups
