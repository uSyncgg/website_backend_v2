import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import cached_property
from typing import TypedDict

from openai import AsyncOpenAI
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import AfterCommit
from app.core.errors import DomainError, FieldProblems, InvalidFields, required
from app.models.host_data import LeagueEvents, PrizeBasis, Region, Season, TournamentEvents
from app.schemas.addresses import STATES, PickedMatch
from app.schemas.brackets import DEFAULT_PLATFORM
from app.schemas.form_reading import UNUSABLE_VALUE, ReadForm
from app.schemas.listing_edits import ListingEditForm, ListingValues, PickedPlaceFields
from app.services import (
    claim_settling,
    claimed_divisions,
    event_posting,
    lan_address,
    league_details,
    league_parents,
    listed_rules,
    lookups,
    search_text,
    staff_changes,
)
from app.services import event_lifecycle as lifecycle
from app.services import event_permissions as permissions
from app.services.claim_outcomes import OutcomeEmail, send_after_commit
from app.services.event_actions import Action
from app.services.event_editing import countries_for
from app.services.event_identity import (
    EventAndBracket,
    PublishedEventView,
    league_path_taken,
    path_of,
    published_view,
    require_league_path_free,
)
from app.services.lan_address import LanAddress
from app.services.listed_leagues import in_year_order
from app.services.listed_publishing import refuse_unfitting_fields
from app.services.listing_values import (
    as_record,
    require_editable,
    type_in_form,
)
from app.services.naming import name_refusal

# Changing a listed event's details once it's posted, for its owner and uSync staff alike. What each
# fact has to follow is posting's (listed_rules, league_details). Only the facts an edit changes are checked, as an
# older event can have others that break today's rules.

_PLACE = ("address", "city", "state", "timezone")


class _EventColumns(TypedDict, total=False):
    """What an edit changes on the event, named as the columns of `events`."""

    name: str
    description: str
    starts_at: datetime | None
    end_date: date | None
    timezone: str | None
    game_id: int
    team_size: int | None
    external_url: str
    entry_fee_cents: int | None
    prize_cents: int | None
    prize_basis: PrizeBasis | None
    details: list[str]
    fee_details: list[str]
    verified: bool
    seo_title: str | None
    seo_description: str | None


class _TournamentColumns(TypedDict, total=False):
    game_title_id: int | None
    game_mode_id: int | None
    platform: str
    best_of: int
    regions: list[Region]
    skills: list[str]


class _LeagueColumns(TypedDict, total=False):
    seasons: list[Season]
    seasonality: None
    region: str
    team_size: str | None
    group: str | None
    is_hs: bool
    is_college: bool


@dataclass
class _Changes:
    """
    What to save, once nothing is wrong with it.

    ::param joins the name of the League Parent a league moves into
    """

    event: _EventColumns = field(default_factory=_EventColumns)
    tournament: _TournamentColumns = field(default_factory=_TournamentColumns)
    league: _LeagueColumns = field(default_factory=_LeagueColumns)
    address: LanAddress | None = None
    joins: str | None = None


@dataclass(frozen=True)
class _Edit:
    """
    An edit of an event that's locked.

    ::param form only what was sent
    ::param now the event as it is
    ::param match looked up by the form's reference
    """

    acting: permissions.ActingOnWhole
    form: ListingEditForm
    now: ListingValues
    match: PickedMatch | None
    problems: FieldProblems

    @cached_property
    def wanted(self) -> ListingValues:
        """The event as it would be. Sending null empties a field."""

        sent = {
            name: getattr(self.form, name)
            for name in self.form.model_fields_set & ListingValues.model_fields.keys()
        }
        for name in ("description", "details", "fee_details", "regions", "skills", "seasons"):
            if name in sent and sent[name] is None:
                sent[name] = "" if name == "description" else []
        if self.form.seasons:
            sent["seasons"] = in_year_order(self.form.seasons)
        return self.now.model_copy(update=sent)

    def changes(self, *names: str) -> bool:
        """Whether any of these fields was sent and isn't what the event already has."""

        wanted = self.wanted
        return any(getattr(wanted, name) != getattr(self.now, name) for name in names)

    def allows(self, action: Action, field: str) -> bool:
        """
        Whether the account may do an action that's checked inside the edit. If not, that's a
        problem with the field, as the client names it.
        """

        refusal = permissions.why_refused(self.acting.actor, action)
        if refusal is not None:
            self.problems.add(field, refusal)
        return refusal is None


async def can_edit(actor: permissions.Actor, target: EventAndBracket, db: AsyncSession) -> bool:
    """Whether edit_listing would take a change from the account now, if nothing is wrong with it."""

    try:
        await permissions.require_on_whole(
            actor, target, permissions.editing_details(actor, target), db, lock=False
        )
        require_editable(target.event)
    except DomainError:
        return False
    return True


async def edit_listing(
    user_id: str,
    event_id: str,
    sent: ReadForm[ListingEditForm],
    db: AsyncSession,
    openai: AsyncOpenAI,
    after_commit: AfterCommit,
) -> PublishedEventView:
    """
    Changes what the form sends of a listed event, or refuses it with every problem at once and
    changes nothing. A change by uSync staff is audit logged, and the event's owner told. A league
    without an owner that staff move into a League Parent becomes the parent's owner's.

    ::param event_id the event's own id, or its bracket's public id
    """

    acting = await permissions.whole_event_for_action(
        user_id, event_id, permissions.editing_details, db, lock=False
    )
    event = acting.target.event
    require_editable(event)
    problems = FieldProblems()
    form = sent.fields_reporting(problems, UNUSABLE_VALUE)
    # So no transaction stays open while other services answer.
    await db.commit()
    match: PickedMatch | None = None
    if form.reference is not None and event.event_type == "lan":
        with problems.gathering():
            match = await lan_address.pick(form.reference, countries_for(acting))
    name = (form.name or "").strip()
    if name and name != event.name and not acting.only_as_staff:
        refusal = await name_refusal(name, openai, "event name")
        if refusal is not None:
            problems.add("name", refusal)

    parents_owner = (
        await claimed_divisions.owner_of_new_division(form.league_parent, db)
        if form.league_parent is not None
        else None
    )
    # Again, as the event can be cancelled, converted or change hands meanwhile.
    locked = await permissions.whole_event_for_action(
        user_id, str(event.id), permissions.editing_details, db
    )
    event = locked.target.event
    require_editable(event)
    async with search_text.keeping_current(event, locked, db) as changing:
        changes = await _checked(_Edit(locked, form, changing.before, match, problems), db)
        try:
            await _save(event.id, changes, locked, db)
            await db.flush()
        except IntegrityError as error:
            # Another league took its URL in the new game since that was checked.
            if "uq_events_league_game_path" in str(error.orig):
                raise league_path_taken("league") from error
            raise
    await staff_changes.record_edit(
        locked, as_record(changing.before), as_record(changing.after), db
    )
    claim_emails: list[OutcomeEmail] = []
    # Once the edit is recorded, or the new owner is told of a change to an event that wasn't theirs.
    if changes.joins is not None and parents_owner is not None and event.user_id is None:
        claim_emails = await claim_settling.give_moved_division(
            event, parents_owner, changes.joins, db
        )
    await db.commit()
    after_commit.listing_caches.clear()
    send_after_commit(claim_emails, after_commit)
    return published_view(event)


async def _save(
    event_id: uuid.UUID,
    changes: _Changes,
    locked: permissions.ActingOnWhole,
    db: AsyncSession,
) -> None:
    event = locked.target.event
    for column, value in changes.event.items():
        setattr(event, column, value)
    if changes.address is not None:
        await lan_address.change_address(event, changes.address, event.starts_at, db)
    if changes.tournament:
        tournament = await db.get_one(TournamentEvents, event_id)
        for column, value in changes.tournament.items():
            setattr(tournament, column, value)
    if changes.league:
        league = await db.get_one(LeagueEvents, event_id)
        for column, value in changes.league.items():
            setattr(league, column, value)


async def _checked(edit: _Edit, db: AsyncSession) -> _Changes:
    problems, event = edit.problems, edit.acting.target.event
    listed_type = type_in_form(event)
    changes = _Changes()
    refuse_unfitting_fields(listed_type, edit.form, problems)
    if listed_type != "league":
        await _check_moving_start(edit, db)
    _check_shared(edit, changes)
    if listed_type == "tournament":
        await _check_tournament(edit, changes, db)
    elif listed_type == "league":
        await _check_league(edit, changes, db)
    else:
        await _check_lan(edit, changes, db)
    problems.raise_if_any()
    return changes


async def _check_moving_start(edit: _Edit, db: AsyncSession) -> None:
    if not edit.changes("starts_at"):
        return
    await permissions.require_moving_start(edit.acting, db)
    starts_at = edit.wanted.starts_at
    if starts_at is not None and not _may_set_past_start(edit):
        with edit.problems.gathering():
            event_posting.refuse_past_start(starts_at)


def _may_set_past_start(edit: _Edit) -> bool:
    return permissions.can(edit.acting.actor, "set_past_listed_start")


def _check_shared(edit: _Edit, changes: _Changes) -> None:
    """What every type of listed event has."""

    problems, wanted, event = edit.problems, edit.wanted, changes.event
    if edit.changes("name"):
        with problems.gathering():
            event["name"] = event_posting.event_name(wanted.name)
    if edit.changes("starts_at"):
        with problems.gathering():
            event["starts_at"] = event_posting.required_start(wanted.starts_at)
    if edit.changes("external_url"):
        with problems.gathering():
            event["external_url"] = listed_rules.external_url(wanted.external_url)
    if edit.changes("entry_fee_cents", "fee_details"):
        with problems.gathering():
            listed_rules.check_cost(
                type_in_form(edit.acting.target.event), wanted.entry_fee_cents, wanted.fee_details
            )
    if edit.changes("prize_cents", "prize_basis"):
        with problems.gathering():
            prize = listed_rules.prize(wanted.prize_cents, wanted.prize_basis)
            event["prize_cents"], event["prize_basis"] = prize.cents, prize.basis
    event["description"] = wanted.description
    event["details"] = wanted.details
    event["entry_fee_cents"] = wanted.entry_fee_cents
    event["fee_details"] = wanted.fee_details
    _check_what_only_staff_change(edit, event)


def _check_what_only_staff_change(edit: _Edit, event: _EventColumns) -> None:
    wanted = edit.wanted
    if edit.changes("verified") and edit.allows("verify_listed_event", "verified"):
        with edit.problems.gathering():
            if edit.acting.target.event.host_profile_id is not None:
                raise InvalidFields.one(
                    "verified", "This event is verified if its host is. Leave it out."
                )
            event["verified"] = required(
                edit.form.verified, "verified", "Say whether the event is verified."
            )
    if edit.changes("seo_title") and edit.allows("write_listed_search_text", "seoTitle"):
        event["seo_title"] = wanted.seo_title or None
    if edit.changes("seo_description") and edit.allows(
        "write_listed_search_text", "seoDescription"
    ):
        event["seo_description"] = wanted.seo_description or None


async def _check_tournament(edit: _Edit, changes: _Changes, db: AsyncSession) -> None:
    problems, wanted = edit.problems, edit.wanted
    event, tournament = changes.event, changes.tournament
    if edit.changes("game", "game_title", "game_mode"):
        with problems.gathering():
            if edit.changes("game"):
                event_posting.check_tournament_game("tournament", wanted.game)
            picked = await lookups.resolve_listed_game(
                wanted.game, wanted.game_title, wanted.game_mode, db
            )
            event["game_id"] = picked.game.id
            tournament["game_title_id"] = picked.title.id if picked.title else None
            tournament["game_mode_id"] = picked.mode.id if picked.mode else None
    if edit.changes("team_size"):
        with problems.gathering():
            event["team_size"] = event_posting.players_per_side(wanted.team_size)
    if edit.changes("best_of"):
        with problems.gathering():
            tournament["best_of"] = event_posting.odd_best_of(wanted.best_of)
    if edit.changes("regions"):
        with problems.gathering():
            tournament["regions"] = listed_rules.regions(wanted.regions)
    if edit.changes("skills"):
        with problems.gathering():
            tournament["skills"] = listed_rules.skills(wanted.skills)
    if edit.changes("platform"):
        tournament["platform"] = wanted.platform or DEFAULT_PLATFORM
    if edit.changes("starts_at", "end_date", "timezone"):
        with problems.gathering():
            listed_rules.check_optional_last_day(wanted.end_date, wanted.timezone, wanted.starts_at)
            event["end_date"], event["timezone"] = wanted.end_date, wanted.timezone


async def _check_league(edit: _Edit, changes: _Changes, db: AsyncSession) -> None:
    problems, wanted = edit.problems, edit.wanted
    event, league = changes.event, changes.league
    if edit.changes("team_size"):
        with problems.gathering():
            size = league_details.team_size(wanted.team_size)
            event["team_size"], league["team_size"] = size.players_per_side, size.other_sizes
    if edit.changes("region"):
        with problems.gathering():
            league["region"] = league_details.region(wanted.region)
    if edit.changes("league_type"):
        with problems.gathering():
            league_type = league_parents.league_type_columns(wanted.league_type)
            league["is_hs"], league["is_college"] = league_type["is_hs"], league_type["is_college"]
    with problems.gathering():
        league_details.refuse_start_time(wanted.starts_at)
    if edit.changes("seasons", "start_date", "end_date", "timezone"):
        await _check_when_league_runs(edit, changes, db)
    await _check_moving_league(edit, changes, db)


async def _check_when_league_runs(edit: _Edit, changes: _Changes, db: AsyncSession) -> None:
    problems, wanted, event = edit.problems, edit.wanted, edit.acting.target.event
    picks_seasons_or_start = (edit.changes("seasons") and bool(wanted.seasons)) or (
        edit.changes("start_date") and wanted.start_date is not None
    )
    keeps_text = wanted.season_text is not None and not picks_seasons_or_start
    if not keeps_text:
        changes.league["seasonality"] = None
    changes.league["seasons"] = wanted.seasons
    starts_at = league_details.starts_at(wanted.start_date, wanted.timezone)
    # The day can stay and still start at another moment, in another timezone.
    if edit.changes("start_date", "timezone") and starts_at != event.starts_at:
        changes.event["starts_at"] = starts_at
        await permissions.require_moving_start(edit.acting, db)
        moves_day = edit.changes("start_date") and not _may_set_past_start(edit)
        if wanted.start_date is not None and moves_day:
            with problems.gathering():
                league_details.refuse_past_start_date(wanted.start_date, wanted.timezone)
    with problems.gathering():
        dates = league_details.dates(
            wanted.seasons,
            wanted.start_date,
            None if _is_last_seasons_end(edit) else wanted.end_date,
            wanted.timezone,
            has_season_text=keeps_text,
        )
        changes.event["end_date"], changes.event["timezone"] = dates.end_date, dates.timezone
        if not _may_set_past_start(edit):
            _refuse_last_seasons_start(edit, dates)


def _refuse_last_seasons_start(edit: _Edit, dates: league_details.LeagueDates) -> None:
    """
    Refuses an edit between seasons that keeps the last season's start and makes it current again,
    whichever field does that. The league's owner couldn't move that start any more.
    """

    if dates.starts_at is None or edit.changes("start_date"):
        return
    would_run = lifecycle.ListedDates("league", dates.starts_at, dates.end_date, dates.timezone)
    if lifecycle.between_seasons(edit.acting.target.event) and not would_run.over():
        raise InvalidFields.one(
            "startDate",
            "This would bring last season's start back. Add the next season's start date too.",
        )


def _is_last_seasons_end(edit: _Edit) -> bool:
    """
    Whether the last day is one the league's page stopped showing, from before the next season's
    start. Whoever sets that start can't see it, so they aren't asked to change it.
    """

    start_date, end_date = edit.wanted.start_date, edit.now.end_date
    return (
        "end_date" not in edit.form.model_fields_set
        and edit.changes("start_date")
        and end_date is not None
        and (start_date is None or end_date < start_date)
        and lifecycle.between_seasons(edit.acting.target.event)
    )


async def _check_moving_league(edit: _Edit, changes: _Changes, db: AsyncSession) -> None:
    """To another game, League Parent or both, which have to match."""

    problems, wanted = edit.problems, edit.wanted
    changes_parent = edit.changes("league_parent") and edit.allows(
        "move_league_between_parents", "leagueParent"
    )
    changes_game = edit.changes("game")
    if changes_game:
        with problems.gathering():
            game = await lookups.game_by_key(wanted.game, db)
            changes.event["game_id"] = game.id
            path = path_of(edit.acting.target.event)
            await require_league_path_free(path, game.name, "league", db)
    parent_id = wanted.league_parent if changes_parent else edit.now.league_parent
    if changes_parent and parent_id is None:
        changes.league["group"] = None
    elif parent_id is not None and (changes_parent or changes_game):
        with problems.gathering():
            name = await league_parents.parent_to_join(
                parent_id,
                wanted.game,
                db,
                mismatch_on="leagueParent" if changes_parent else "game",
            )
            changes.league["group"] = name
            if changes_parent:
                changes.joins = name


async def _check_lan(edit: _Edit, changes: _Changes, db: AsyncSession) -> None:
    """A LAN or a convention, which has no game or team size."""

    problems, wanted, event = edit.problems, edit.wanted, changes.event
    has_bracket = edit.acting.target.bracket is not None
    if edit.changes("game"):
        with problems.gathering():
            _refuse_once_bracket_built(has_bracket, "game", "game")
            event["game_id"] = (await lookups.game_by_key(wanted.game, db)).id
    if edit.changes("team_size"):
        with problems.gathering():
            _refuse_once_bracket_built(has_bracket, "teamSize", "team size")
            event["team_size"] = event_posting.players_per_side(wanted.team_size)
    if (edit.match is not None or edit.changes(*_PLACE)) and _may_move_there(edit):
        with problems.gathering():
            changes.address = _new_address(edit)
    dates_change = edit.changes("starts_at", "end_date")
    timezone = changes.address.timezone if changes.address else edit.now.timezone
    starts_at = wanted.starts_at
    if changes.address is not None:
        # A start that's sent is an exact moment, even if it's the one the event had.
        starts_at = await lan_address.start_after_move(
            edit.acting.target.event,
            changes.address,
            lambda: permissions.require_moving_start(edit.acting, db),
            problems,
            given_start=starts_at if "starts_at" in edit.form.model_fields_set else None,
            keeps_last_day=not dates_change,
        )
        # Missing, it's already a problem (_check_shared).
        if starts_at is not None:
            event["starts_at"] = starts_at
    if dates_change:
        with problems.gathering():
            last_day = listed_rules.last_day_of_lan(wanted.end_date)
            event["end_date"] = last_day
            if timezone is not None:
                listed_rules.refuse_end_before_start(last_day, timezone, starts_at)


def _refuse_once_bracket_built(has_bracket: bool, key: str, words: str) -> None:
    if has_bracket:
        raise InvalidFields.one(
            key, f"uSync staff built a bracket for this LAN, so its {words} can't change."
        )


def _may_move_there(edit: _Edit) -> bool:
    """Whoever edits a LAN staff put in Canada can correct its street address."""

    wanted = edit.wanted
    moves_town = edit.changes("state") or (edit.changes("city") and bool(wanted.city))
    if not moves_town or wanted.state in STATES:
        return True
    return edit.allows("move_listed_lan_to_canada", "state")


def _new_address(edit: _Edit) -> LanAddress:
    """
    Where the LAN moves to: the match picked, or a city, state and timezone entered by hand. A
    change to a place entered by hand keeps the parts that aren't sent.
    """

    wanted, now = edit.wanted, edit.now
    was_by_hand = now.address is not None and now.matched_address is None
    by_hand: ListingValues | ListingEditForm = wanted if was_by_hand else edit.form
    return lan_address.address_to_publish(
        PickedPlaceFields(
            address=wanted.address,
            address_match=edit.match,
            city=by_hand.city,
            state=by_hand.state,
            timezone=by_hand.timezone,
        )
    )
