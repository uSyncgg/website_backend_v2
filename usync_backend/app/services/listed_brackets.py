import uuid
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import ColumnElement, delete, func, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import AfterCommit
from app.core.errors import Conflict, DomainError
from app.models.admin import ActionDetails
from app.models.brackets import (
    BracketEntries,
    BracketEntrySource,
    BracketEvents,
    Brackets,
    BracketSeeds,
)
from app.models.games import Games, GameTitles, Rulesets
from app.models.host_data import Events, LanEvents
from app.models.pass_orders import EventPassTiers, PassOrders, PassPlayer
from app.schemas.events import LanBracketOut
from app.schemas.lan_entrants import LanEntrantOut, LanEntrantsOut
from app.schemas.staff_passes import (
    StaffPassBracket,
    StaffPassBracketCreate,
    StaffPassEntrant,
    StaffPassEntrantAdd,
    StaffPassEntrantChange,
    StaffPassEntrantsOut,
    StaffPassPossibleDuplicate,
)
from app.services import bracket_access as access
from app.services import bracket_engine as engine
from app.services import event_lifecycle as lifecycle
from app.services import event_permissions as permissions
from app.services import event_posting, lookups, search_text, staff_changes
from app.services.admin_audit import old_and_new
from app.services.event_actions import Action
from app.services.event_identity import (
    EventAndBracket,
    add_listed_lan_bracket,
    facts_of,
    lock_events,
    with_brackets,
)
from app.services.event_permissions import ActingOn
from app.services.listed_lans import (
    CONVENTIONS,
    lan_or_404,
    listed_and_hosted_lans,
    listed_lans,
)
from app.services.naming import new_public_id

# The bracket of a listed LAN's main event (spec #148), which its owner or uSync staff create. It's on
# the LAN's own event and reuses the hosted bracket stack, but isn't a hosted event: hosted listings
# leave it out.

PASS_ORDER: BracketEntrySource = "pass_order"
HAND_ADDED: BracketEntrySource = "hand_added"
# Stands in for a team name missing from a pass order (a competitor pass order always has one).
UNNAMED_TEAM = "Unnamed team"
# Basai Crown Series plays Modern Warfare 4 under CDL Competitive Settings (#158), so a Call of
# Duty listed LAN's bracket gets both. Temporary, until the listed LAN bracket overhaul.
CALL_OF_DUTY = "call_of_duty"
CALL_OF_DUTY_TITLE = "modern_warfare_4"
CALL_OF_DUTY_RULESET = "cdl"

# The LAN's event id, or its bracket's public id.
type BracketKey = uuid.UUID | str


@dataclass(frozen=True)
class EntrantList:
    """
    A listed LAN bracket's entrants. Staff and whoever runs the LAN are each sent their own version:
    only staff may see which pass order an entrant came from.

    ::param rows each entrant with the team name on its pass order, if it has one
    """

    bracket: StaffPassBracket
    team_size: int
    rows: list[tuple[BracketEntries, str | None]]

    def for_staff(self) -> StaffPassEntrantsOut:
        return StaffPassEntrantsOut(
            bracket=self.bracket,
            team_size=self.team_size,
            entrants=[
                StaffPassEntrant.model_validate(
                    {
                        "id": entry.id,
                        "source": entry.source,
                        "pass_order_id": entry.pass_order_id,
                        "name": entry.name,
                        "purchased_name": purchased_name,
                        "gamertags": entry.gamertags,
                        "excluded": entry.excluded,
                    }
                )
                for entry, purchased_name in self.rows
            ],
            possible_duplicates=_possible_duplicates(self.rows),
        )

    def for_hosts(self) -> LanEntrantsOut:
        return LanEntrantsOut(
            status=self.bracket.status,
            team_size=self.team_size,
            entrants=[
                LanEntrantOut.model_validate(
                    {
                        "id": entry.id,
                        "source": entry.source,
                        "name": entry.name,
                        "purchased_name": purchased_name,
                        "gamertags": entry.gamertags,
                        "excluded": entry.excluded,
                    }
                )
                for entry, purchased_name in self.rows
            ],
            possible_duplicates=_possible_duplicates(self.rows),
        )


async def linked_bracket(lan_id: uuid.UUID, db: AsyncSession) -> StaffPassBracket | None:
    """
    The listed LAN's bracket, or None if it has none yet.

    ::param lan_id the listed LAN's event id
    ::param db the database session (read-only is fine)
    """

    return await _bracket_out(_is_bracket_of(lan_id), db)


async def _bracket_out(condition: ColumnElement[bool], db: AsyncSession) -> StaffPassBracket | None:
    row = await _bracket_row(condition, db)
    if row is None:
        return None
    public_id, status = row
    return StaffPassBracket.model_validate({"public_id": public_id, "status": status or "draft"})


async def published_bracket(lan_path: str, db: AsyncSession) -> LanBracketOut | None:
    """
    A LAN's bracket once it's published, for the LAN's own page, listed or hosted. The live site
    asks for it on both. A draft stays hidden there, as it's still being built.

    ::param lan_path the LAN's path, without its leading "/"
    ::param db the database session

    ::return the bracket, None if it has none published yet, or 404 for an unknown LAN
    """

    lan = await lan_or_404(listed_and_hosted_lans(), lan_path, db)
    row = await _bracket_row(BracketEvents.event_id == lan.event_id, db)
    if row is None or row[1] not in ("published", "complete"):
        return None
    public_id, status = row
    return LanBracketOut.model_validate({"public_id": public_id, "status": status})


async def _bracket_row(
    condition: ColumnElement[bool], db: AsyncSession
) -> tuple[str, str | None] | None:
    """
    The public id and status (None before any seeding is saved) of the bracket, if any.

    ::param condition which one, as a condition on BracketEvents
    """

    row = (
        await db.execute(
            select(BracketEvents.public_id, Brackets.status)
            .outerjoin(Brackets, Brackets.event_id == BracketEvents.id)
            .where(condition)
        )
    ).first()
    return None if row is None else (row[0], row[1])


def _is_bracket_of(key: BracketKey) -> ColumnElement[bool]:
    # The key comes from the URL, so it could be a hosted event's.
    found = BracketEvents.public_id == key
    if isinstance(key, uuid.UUID):
        found = BracketEvents.event_id == key
    return found & access.listed_lan_bracket_clause()


async def create_listed_bracket(
    user_id: str,
    lan_id: uuid.UUID,
    body: StaffPassBracketCreate,
    db: AsyncSession,
    after_commit: AfterCommit,
) -> StaffPassBracket:
    """
    Creates a listed LAN's bracket, on the LAN's own event: the LAN's name, game, venue and host
    (if any), the team size of its competitor pass tiers (those that need a team), in person, free
    and with registration closed. The LAN starts when the bracket does. A Call of Duty LAN's
    bracket plays Modern Warfare 4 under CDL Competitive Settings; other games get no title or
    ruleset. No seeding is saved yet.

    The start has to be the LAN's own where the account couldn't move that, or the LAN's owner could
    bring one that has started back to Upcoming by creating its bracket.

    ::param user_id the signed in account
    ::param lan_id the listed LAN's event id
    ::param db the database session

    ::return the new bracket, or 404 for an unknown LAN or one without pass tiers, 409 if it
    already has a bracket, was cancelled or can't have one, 422 for bad settings or a start after the LAN's end
    """

    has_tiers = select(EventPassTiers.id).where(EventPassTiers.event_id == LanEvents.event_id)
    # The lock makes a second, concurrent create wait and then see the first bracket. key_share, so
    # it doesn't hold up new rows that point at the event, whose foreign key check locks it too.
    lan = await db.scalar(
        listed_lans()
        .where(LanEvents.event_id == lan_id, has_tiers.exists())
        .with_for_update(of=Events, key_share=True)
    )
    if lan is None:
        raise HTTPException(status_code=404, detail="No listed LAN with pass tiers has this id.")
    event = lan.event
    [target] = await with_brackets([event], db)
    actor = await permissions.actor_on_whole(user_id, target, db)
    acting, from_lan = await _require_creatable(actor, target, db, lock=True)
    bracket_format = await lookups.bracket_format(body.format, db)
    final_best_of = body.final_best_of if bracket_format.has_final else None
    if body.best_of % 2 == 0 or (final_best_of is not None and final_best_of % 2 == 0):
        raise HTTPException(status_code=422, detail="Best of has to be odd.")
    _check_group_stage(bracket_format.key, body)

    bracket = BracketEvents(
        id=uuid.uuid4(),
        public_id=new_public_id("evt-"),
        game_title_id=from_lan.title_id,
        ruleset_id=from_lan.ruleset_id,
        format=bracket_format.key,
        best_of=body.best_of,
        final_best_of=final_best_of,
        group_count=body.group_count,
        group_best_of=body.group_best_of,
        location_type="in_person",
    )
    # Its entrants come from the listed LAN's passes, never from sign-ups.
    lifecycle.start_sign_ups(bracket, False)
    moves_start = body.starts_at != event.starts_at
    if moves_start:
        await permissions.require_moving_start(acting, db)
        if not permissions.can(actor, "set_past_listed_start"):
            event_posting.refuse_past_start(body.starts_at)
    async with search_text.keeping_current(event, acting, db):
        await add_listed_lan_bracket(
            bracket, event, db, starts_at=body.starts_at, team_size=from_lan.team_size
        )
    await staff_changes.record_created_bracket(
        acting,
        bracket,
        db,
        {"format": bracket.format, "starts_at": body.starts_at.isoformat()},
    )
    await db.commit()
    if moves_start:
        after_commit.listing_caches.clear()
    return StaffPassBracket(public_id=bracket.public_id, status="draft")


async def can_create_listed_bracket(
    actor: permissions.Actor, target: EventAndBracket, db: AsyncSession
) -> bool:
    """Whether create_listed_bracket would take settings from the account now."""

    try:
        await _require_creatable(actor, target, db, lock=False)
    except DomainError:
        return False
    return True


@dataclass(frozen=True)
class _TakenFromLan:
    """What a bracket gets from its LAN rather than from whoever creates it."""

    team_size: int
    title_id: int | None
    ruleset_id: int | None


async def _require_creatable(
    actor: permissions.Actor, target: EventAndBracket, db: AsyncSession, *, lock: bool
) -> tuple[permissions.ActingOnWhole, _TakenFromLan]:
    """
    The one rule for creating a listed LAN's bracket: who may, when, and only if the LAN has none yet
    and can have one.

    ::param lock as permissions.require_on_whole
    """

    acting = await permissions.require_on_whole(
        actor, target, "create_listed_bracket", db, lock=lock
    )
    # After who may, as a draft is hidden from everyone else.
    if target.bracket is not None:
        raise Conflict("This listed LAN already has a bracket.")
    return acting, await _taken_from_lan(target.event, db)


async def _taken_from_lan(event: Events, db: AsyncSession) -> _TakenFromLan:
    """Refused (Conflict) if the LAN can't have a bracket."""

    team_size = await _competitor_team_size(event.id, db)
    title_id, ruleset_id = await _title_and_ruleset(await _game_of(event, db), db)
    return _TakenFromLan(team_size, title_id, ruleset_id)


def _check_group_stage(format_key: str, body: StaffPassBracketCreate) -> None:
    """422 unless the group count and group best of are both set for a group stage format, and
    neither is for any other."""

    if not engine.has_group_stage(format_key):
        if body.group_count is not None or body.group_best_of is not None:
            raise HTTPException(
                status_code=422, detail="Only a format with a group stage takes groups."
            )
        return
    if body.group_count is None or body.group_best_of is None:
        raise HTTPException(
            status_code=422, detail="Pick the number of groups and the best of group matches."
        )
    if body.group_best_of % 2 == 0:
        raise HTTPException(status_code=422, detail="Group matches need an odd best of.")


async def _competitor_team_size(lan_id: uuid.UUID, db: AsyncSession) -> int:
    """The team size every competitor pass tier (one that needs a team) shares."""

    sizes = (
        (
            await db.execute(
                select(EventPassTiers.team_size)
                .where(EventPassTiers.event_id == lan_id, EventPassTiers.requires_team.is_(True))
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    if not sizes:
        raise Conflict("This listed LAN has no pass tier that needs a team.")
    if len(sizes) > 1:
        raise Conflict("This listed LAN's pass tiers that need a team have different team sizes.")
    if not 1 <= sizes[0] <= 10:
        raise Conflict("Brackets take teams of 1 to 10 players.")
    return sizes[0]


async def _game_of(event: Events, db: AsyncSession) -> Games:
    if event.game_id is None:
        raise Conflict(f"Brackets don't support this listed LAN's game, {CONVENTIONS}.")
    return await db.get_one(Games, event.game_id)


async def _title_and_ruleset(game: Games, db: AsyncSession) -> tuple[int | None, int | None]:
    """
    Only Call of Duty gets a title and ruleset: Basai Crown Series is the only listed LAN with a
    bracket before the overhaul. A missing row is a 409, not a silent null, so Basai's bracket
    never goes out without its rules.
    """

    if game.key != CALL_OF_DUTY:
        return None, None
    title_id = await db.scalar(
        select(GameTitles.id).where(
            GameTitles.game_id == game.id, GameTitles.key == CALL_OF_DUTY_TITLE
        )
    )
    ruleset_id = await db.scalar(
        select(Rulesets.id).where(Rulesets.game_id == game.id, Rulesets.key == CALL_OF_DUTY_RULESET)
    )
    if title_id is None or ruleset_id is None:
        raise Conflict("Call of Duty's Modern Warfare 4 title or CDL ruleset is missing.")
    return title_id, ruleset_id


async def list_entrants(user_id: str, key: BracketKey, db: AsyncSession) -> EntrantList:
    """
    The entrant list of a listed LAN's bracket, reconciled with its paid pass orders first while
    the bracket is a draft.

    ::param user_id the signed in account
    ::param key the LAN's event id, or its bracket's public id
    ::param db a writable database session; this commits the reconcile

    ::return the entrants, or 404 if the LAN has no bracket
    """

    event = (await _reconciled(user_id, key, "see_listed_bracket_entrants", db)).event
    await db.commit()
    return await _entrant_list(event, db)


async def add_entrant(
    user_id: str, key: BracketKey, body: StaffPassEntrantAdd, db: AsyncSession
) -> EntrantList:
    """
    Adds a team by hand, for one that paid the LAN outside uSync. Its name must be free in the
    bracket, ignoring case.

    ::param user_id the signed in account
    ::param key the LAN's event id, or its bracket's public id
    ::param body the team's name and optional gamertags (up to the team size)
    ::param db the database session

    ::return the entrant list, or 404 if the LAN has no bracket, 409 if the bracket isn't a draft
    or the name is taken, 422 for too many gamertags
    """

    acting = await _editable(user_id, key, "add_listed_bracket_entrant", db)
    event = acting.event
    gamertags = _checked_gamertags(body.gamertags, facts_of(event).team_size)
    await _check_name_free(event, body.name, None, db)
    db.add(
        BracketEntries(
            id=uuid.uuid4(),
            event_id=event.id,
            name=body.name,
            status="signed_up",
            source=HAND_ADDED,
            gamertags=gamertags,
        )
    )
    await staff_changes.record_on_bracket(acting, "event_entrant_add", db, {"entrant": body.name})
    await db.commit()
    return await _entrant_list(event, db)


async def change_entrant(
    user_id: str,
    key: BracketKey,
    entrant_id: uuid.UUID,
    body: StaffPassEntrantChange,
    db: AsyncSession,
) -> EntrantList:
    """
    Edits an entrant's name or gamertags, or excludes or includes a pass order entrant. Only the
    entrant changes, never its pass order. An excluded entrant leaves the draft seeding; included
    again, it's back among the entrants to seed.

    ::param user_id the signed in account
    ::param key the LAN's event id, or its bracket's public id
    ::param entrant_id the entrant's bracket entry id
    ::param body the fields to change
    ::param db the database session

    ::return the entrant list, or 404 for an unknown bracket or entrant, 409 if the bracket isn't
    a draft, the name is taken or a hand-added entrant is excluded, 422 for too many gamertags
    """

    acting = await _editable(user_id, key, "change_listed_bracket_entrant", db)
    event = acting.event
    entry = await _entrant(event, entrant_id, db)
    before = _entrant_record(entry)
    if body.name is not None and body.name != entry.name:
        await _check_name_free(event, body.name, entry.id, db)
        entry.name = body.name
    if body.gamertags is not None:
        entry.gamertags = _checked_gamertags(body.gamertags, facts_of(event).team_size)
    if body.excluded is not None and body.excluded != entry.excluded:
        if entry.source != PASS_ORDER:
            raise HTTPException(
                status_code=409,
                detail="Only pass order entrants can be excluded. Remove a hand-added one instead.",
            )
        entry.excluded = body.excluded
        if body.excluded:
            await db.execute(delete(BracketSeeds).where(BracketSeeds.entry_id == entry.id))
    changes = old_and_new(before, _entrant_record(entry))
    if changes:
        await staff_changes.record_on_bracket(
            acting, "event_entrant_edit", db, {"entrant": entry.name, **changes}
        )
    await db.commit()
    return await _entrant_list(event, db)


def _entrant_record(entry: BracketEntries) -> ActionDetails:
    """Everything change_entrant can change, as the audit log says it."""

    return {
        "name": entry.name,
        "gamertags": ", ".join(entry.gamertags),
        "excluded": entry.excluded,
    }


async def remove_entrant(
    user_id: str, key: BracketKey, entrant_id: uuid.UUID, db: AsyncSession
) -> EntrantList:
    """
    Removes a hand-added entrant (and its draft seed). Pass order entrants are excluded instead.

    ::param user_id the signed in account
    ::param key the LAN's event id, or its bracket's public id
    ::param entrant_id the entrant's bracket entry id
    ::param db the database session

    ::return the entrant list, or 404 for an unknown bracket or entrant, 409 if the bracket isn't
    a draft or the entrant came from a pass order
    """

    acting = await _editable(user_id, key, "remove_listed_bracket_entrant", db)
    event = acting.event
    entry = await _entrant(event, entrant_id, db)
    if entry.source != HAND_ADDED:
        raise HTTPException(
            status_code=409,
            detail="Pass order entrants can't be removed. Exclude it instead.",
        )
    await staff_changes.record_on_bracket(
        acting, "event_entrant_remove", db, {"entrant": entry.name}
    )
    await db.delete(entry)
    await db.commit()
    return await _entrant_list(event, db)


async def _reconciled(user_id: str, key: BracketKey, action: Action, db: AsyncSession) -> ActingOn:
    """
    The account acting on the listed LAN's bracket, row-locked and reconciled (uncommitted). 404 if
    none; the action's refusal unless the account may do it, or if the LAN was cancelled.
    """

    locked = await lock_events(select(BracketEvents).where(_is_bracket_of(key)), db)
    if not locked:
        detail = (
            "No listed LAN bracket has this id."
            if isinstance(key, str)
            else "This listed LAN has no bracket."
        )
        raise HTTPException(status_code=404, detail=detail)
    [event] = locked
    actor = await permissions.actor_for(user_id, event, db)
    acting = await permissions.require_on_bracket(actor, event, action, db, lock=False)
    await reconcile_entrants(event, db)
    return acting


async def _editable(user_id: str, key: BracketKey, action: Action, db: AsyncSession) -> ActingOn:
    """Like _reconciled, but 409 once the bracket isn't a draft: its entrants are final."""

    acting = await _reconciled(user_id, key, action, db)
    if not await _is_draft(acting.event, db):
        raise HTTPException(
            status_code=409,
            detail="The bracket is published, so its entrants can't change. Unpublish it first.",
        )
    return acting


async def _is_draft(event: BracketEvents, db: AsyncSession) -> bool:
    """Whether the event's bracket is still a draft, including before any seeding is saved."""

    status = await db.scalar(select(Brackets.status).where(Brackets.event_id == event.id))
    return status in (None, "draft")


async def _entrant(event: BracketEvents, entrant_id: uuid.UUID, db: AsyncSession) -> BracketEntries:
    entry = await db.scalar(
        select(BracketEntries)
        .where(
            BracketEntries.id == entrant_id,
            BracketEntries.event_id == event.id,
            BracketEntries.source.is_not(None),
        )
        .with_for_update()
    )
    if entry is None:
        raise HTTPException(status_code=404, detail="This bracket has no such entrant.")
    return entry


async def _check_name_free(
    event: BracketEvents, name: str, entrant_id: uuid.UUID | None, db: AsyncSession
) -> None:
    """409 if another entrant (excluded ones too) has the name, ignoring case."""

    taken = await db.scalar(
        select(BracketEntries.name).where(
            BracketEntries.event_id == event.id,
            BracketEntries.source.is_not(None),
            func.lower(BracketEntries.name) == func.lower(name),
            BracketEntries.id != entrant_id if entrant_id else true(),
        )
    )
    if taken is not None:
        raise HTTPException(status_code=409, detail=f"Another entrant is already called {taken}.")


def _checked_gamertags(gamertags: list[str], team_size: int) -> list[str]:
    """The gamertags typed in, blanks dropped; 422 if more than the team size."""

    kept = [gamertag for gamertag in gamertags if gamertag]
    if len(kept) > team_size:
        raise HTTPException(status_code=422, detail=f"A team has at most {team_size} gamertags.")
    return kept


async def _entrant_list(event: BracketEvents, db: AsyncSession) -> EntrantList:
    bracket = await _bracket_out(BracketEvents.id == event.id, db)
    if bracket is None:
        raise HTTPException(status_code=404, detail="This listed LAN has no bracket.")
    rows = (
        (
            await db.execute(
                select(BracketEntries, PassOrders.team_name)
                .outerjoin(PassOrders, PassOrders.id == BracketEntries.pass_order_id)
                .where(BracketEntries.event_id == event.id, BracketEntries.source.is_not(None))
                .order_by(BracketEntries.registered_at, BracketEntries.id)
            )
        )
        .tuples()
        .all()
    )
    return EntrantList(bracket, facts_of(event).team_size, list(rows))


def _possible_duplicates(
    rows: list[tuple[BracketEntries, str | None]],
) -> list[StaffPassPossibleDuplicate]:
    """
    Pass order entrants whose purchased name another entrant in the bracket has, ignoring case.
    Reconciling still enters such an order under a numbered name ("Alpha (2)"), so whoever runs it
    checks whether it's the same team as, say, a hand-added "Alpha". Excluded entrants don't count.
    """

    entered = [entry for entry, _ in rows if not entry.excluded]
    flagged: list[StaffPassPossibleDuplicate] = []
    for entry, purchased_name in rows:
        if entry.source != PASS_ORDER or entry.excluded:
            continue
        bought_as = _team_name(purchased_name).lower()
        other = next(
            (
                other_entry
                for other_entry in entered
                if other_entry.id != entry.id and other_entry.name.lower() == bought_as
            ),
            None,
        )
        if other is not None:
            flagged.append(StaffPassPossibleDuplicate(entrant_id=entry.id, duplicate_of=other.name))
    return flagged


async def reconcile_entrants(event: BracketEvents, db: AsyncSession) -> None:
    """
    Brings a listed LAN bracket's entrants in line with the LAN's paid competitor pass orders
    (on tiers that need a team) while the bracket is a draft: each new paid order adds an entrant,
    and an entrant whose order is no longer paid is removed (with its draft seed). Entrants that
    stay are left as they are, so edits and exclusions survive. Hand-added entrants are
    never touched, and nothing is written to a pass order. Does nothing for a hosted event or a
    published bracket.

    A new order whose name another entrant already has, ignoring case, gets a numbered name
    ("Alpha (2)") so it still enters; its purchased name shows next to it.

    ::param event the event, row-locked by the caller, who also commits
    ::param db the database session
    """

    if not access.is_listed_lan_bracket(event) or not await _is_draft(event, db):
        return

    paid = (
        (
            await db.execute(
                select(
                    PassOrders.id,
                    PassOrders.team_name,
                    PassOrders.player_info,
                    PassOrders.paid_at,
                    PassOrders.created_at,
                )
                .join(EventPassTiers, EventPassTiers.id == PassOrders.pass_tier_id)
                .where(
                    PassOrders.event_id == event.event_id,
                    PassOrders.payment_status == "paid",
                    EventPassTiers.requires_team.is_(True),
                )
                .order_by(PassOrders.paid_at, PassOrders.id)
            )
        )
        .tuples()
        .all()
    )
    paid_ids = {order_id for order_id, *_ in paid}

    entries = (
        (
            await db.execute(
                select(BracketEntries).where(
                    BracketEntries.event_id == event.id, BracketEntries.source.is_not(None)
                )
            )
        )
        .scalars()
        .all()
    )
    kept: list[BracketEntries] = []
    for entry in entries:
        if entry.source == PASS_ORDER and entry.pass_order_id not in paid_ids:
            await db.delete(entry)
        else:
            kept.append(entry)
    # Removals go first, so a name they free can be taken by a new order.
    await db.flush()

    taken = {entry.name.lower() for entry in kept}
    entered = {entry.pass_order_id for entry in kept}
    for order_id, team_name, player_info, paid_at, created_at in paid:
        if order_id in entered:
            continue
        name = _free_name(_team_name(team_name), taken)
        taken.add(name.lower())
        db.add(
            BracketEntries(
                id=uuid.uuid4(),
                event_id=event.id,
                name=name,
                status="signed_up",
                registered_at=paid_at or created_at,
                source=PASS_ORDER,
                pass_order_id=order_id,
                gamertags=_gamertags(player_info),
            )
        )
    await db.flush()


def _team_name(team_name: str | None) -> str:
    """A pass order's team name as its entrant is named: stripped, or UNNAMED_TEAM if blank."""

    return (team_name or "").strip() or UNNAMED_TEAM


def _free_name(name: str, taken: set[str]) -> str:
    """The name, numbered from 2 until no other entrant has it, ignoring case (taken is lowered)."""

    candidate, number = name, 1
    while candidate.lower() in taken:
        number += 1
        candidate = f"{name} ({number})"
    return candidate


def _gamertags(player_info: list[PassPlayer]) -> list[str]:
    """The buyer's gamertags. Older orders weren't validated, so skip any that aren't text."""

    gamertags: list[str] = []
    for player in player_info if isinstance(player_info, list) else []:
        gamertag = player.get("gamertag") if isinstance(player, dict) else None
        if isinstance(gamertag, str) and gamertag.strip():
            gamertags.append(gamertag.strip())
    return gamertags
