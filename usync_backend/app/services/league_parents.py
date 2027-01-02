import uuid
from collections.abc import Collection
from typing import Literal, TypedDict

from fastapi import UploadFile
from openai import AsyncOpenAI
from sqlalchemy import ColumnElement, delete, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import AfterCommit, LoginClaims
from app.core.errors import Conflict, FieldProblems, InvalidFields, NotFound, required
from app.core.turns import take_turn
from app.models.admin import ActionDetails
from app.models.games import Games
from app.models.host_data import Events, LeagueEvents, LeagueParentEvents
from app.schemas.event_images import OwnImagesOut
from app.schemas.form_reading import UNUSABLE_VALUE, ReadForm
from app.schemas.league_parents import LeagueParentForm, LeagueParentOut, LeagueType
from app.services import event_images, lookups, proof_pictures
from app.services import event_permissions as permissions
from app.services.admin_audit import log_staff_action, old_and_new
from app.services.claim_outcomes import send_after_commit
from app.services.claim_settling import reject_claims_on_deleted
from app.services.event_files import EventFiles, delete_event_files
from app.services.event_identity import league_paths, lock_listings, require_league_path_free
from app.services.event_images import ChangedImages, EventImage
from app.services.event_paths import candidate_paths
from app.services.league_types import league_type_of

# uSync staff managing League Parents (GLOSSARY.md). A parent isn't an event: its row in `events`
# only gives it an id and an owner, and league_parent_events has the rest.


class LeagueTypeColumns(TypedDict):
    """A League Type, as leagues and League Parents store it."""

    is_hs: bool
    is_college: bool


class _Facts(TypedDict, total=False):
    """What a form sets, named as the columns of league_parent_events."""

    name: str
    game: str
    is_hs: bool
    is_college: bool
    verified: bool
    seo_title: str | None
    seo_description: str | None


async def get_league_parent(
    user_id: str, parent_id: uuid.UUID, db: AsyncSession
) -> LeagueParentOut:
    return _view(await _parent_to_manage(user_id, parent_id, db, lock=False))


async def create_league_parent(
    staff: LoginClaims,
    sent: ReadForm[LeagueParentForm],
    db: AsyncSession,
    after_commit: AfterCommit,
) -> LeagueParentOut:
    """Creates a League Parent with a path of its own. Refused with every problem at once."""

    await permissions.require_staff_action(staff["sub"], "manage_league_parent", db)
    # So a name or path found free stays free.
    await take_turn("naming league parents", db)
    facts = await _checked(sent, db, parent=None)
    parent_id = uuid.uuid4()
    path = _free_path(facts["name"], await league_paths(facts["game"], db))
    db.add(Events(id=parent_id, event_type="league_parent"))
    await db.flush()
    parent = LeagueParentEvents(id=parent_id, path=path, **facts)
    db.add(parent)
    await db.flush()
    log_staff_action(
        db,
        staff,
        "league_parent_create",
        {**_about(parent), **_recorded(parent), "path": path},
    )
    created = _view(parent)
    await db.commit()
    after_commit.listing_caches.clear()
    return created


async def edit_league_parent(
    staff: LoginClaims,
    parent_id: uuid.UUID,
    sent: ReadForm[LeagueParentForm],
    db: AsyncSession,
    after_commit: AfterCommit,
) -> LeagueParentOut:
    """Changes what the form sends and keeps the rest. Its divisions follow a new name."""

    # Before the parent, as creating one does.
    await take_turn("naming league parents", db)
    parent = await _parent_to_manage(staff["sub"], parent_id, db, lock=True)
    facts = await _checked(sent, db, parent=parent)
    before = _recorded(parent)
    if "name" in facts and facts["name"] != parent.name:
        await _rename(parent, facts["name"], db)
    for column, value in facts.items():
        setattr(parent, column, value)
    _log_edit(staff, parent, before, db)
    edited = _view(parent)
    await db.commit()
    after_commit.listing_caches.clear()
    return edited


async def delete_league_parent(
    staff: LoginClaims, parent_id: uuid.UUID, db: AsyncSession, after_commit: AfterCommit
) -> None:
    """Deletes one without divisions, with its claims and stored files, and tells waiting claimants."""

    await _parent_to_manage(staff["sub"], parent_id, db, lock=False)
    # First, as filing and approving a claim on the parent do.
    await lock_listings([parent_id], db)
    parent = await _parent_to_manage(staff["sub"], parent_id, db, lock=True)
    if await _has_divisions(parent, db):
        raise Conflict(
            "This league parent has divisions, so it can't be deleted. Past and cancelled ones "
            "count too."
        )
    log_staff_action(db, staff, "league_parent_delete", _about(parent))
    files = EventFiles(
        images=event_images.own_files(parent.id, [parent.banner_img, parent.header_img]),
        proofs=await proof_pictures.of_events([parent_id], db),
    )
    claim_emails = await reject_claims_on_deleted([parent_id], db)
    await db.delete(parent)
    await db.flush()
    await db.execute(delete(Events).where(Events.id == parent_id))
    await db.commit()
    after_commit.listing_caches.clear()
    send_after_commit(claim_emails, after_commit)
    await delete_event_files(files, after_commit.supabase)


async def parent_to_join(
    parent_id: uuid.UUID,
    game: str | None,
    db: AsyncSession,
    *,
    mismatch_on: Literal["leagueParent", "game"] = "leagueParent",
) -> str:
    """
    What a division's `group` has to be: the name of its League Parent, which can't be renamed,
    moved to another game or deleted until the transaction ends.

    ::param game the division's, by its key. None if it's missing, which the caller reports
    ::param mismatch_on the field to report if the games differ: the one that was changed
    """

    parent = (
        await db.execute(
            select(LeagueParentEvents.name, LeagueParentEvents.game, Games.key)
            .outerjoin(Games, Games.name == LeagueParentEvents.game)
            .where(LeagueParentEvents.id == parent_id)
            .with_for_update(of=LeagueParentEvents, read=True, key_share=True)
        )
    ).first()
    if parent is None:
        raise InvalidFields.one("leagueParent", "There's no league parent with this id.")
    if game is not None and parent.key != game:
        raise InvalidFields.one(
            mismatch_on,
            f'"{parent.name}" is a {parent.game} league parent, so its divisions have to be'
            f" {parent.game} leagues too.",
        )
    name: str = parent.name
    return name


def league_type_columns(league_type: LeagueType | None) -> LeagueTypeColumns:
    league_type = required(league_type, "leagueType", "Pick a league type.")
    return {"is_hs": league_type == "high_school", "is_college": league_type == "collegiate"}


async def upload_image(
    staff: LoginClaims,
    parent_id: uuid.UUID,
    image: EventImage,
    file: UploadFile,
    db: AsyncSession,
    openai: AsyncOpenAI,
    after_commit: AfterCommit,
) -> OwnImagesOut:
    await _parent_to_manage(staff["sub"], parent_id, db, lock=False)

    async def save(url: str) -> ChangedImages:
        # Again, as the parent can be deleted during the upload.
        return await _set_image(staff, parent_id, image, url, db)

    return await event_images.replace_image(image, file, parent_id, save, db, openai, after_commit)


async def remove_image(
    staff: LoginClaims,
    parent_id: uuid.UUID,
    image: EventImage,
    db: AsyncSession,
    after_commit: AfterCommit,
) -> OwnImagesOut:
    removed = await _set_image(staff, parent_id, image, None, db)
    return await event_images.commit_change(removed, db, after_commit)


async def _set_image(
    staff: LoginClaims, parent_id: uuid.UUID, image: EventImage, url: str | None, db: AsyncSession
) -> ChangedImages:
    """
    Locks the parent, and changes and logs one of its images. The caller commits.

    ::param url None to remove the image
    """

    parent = await _parent_to_manage(staff["sub"], parent_id, db, lock=True)
    before = _recorded(parent)
    changed = event_images.set_images(parent, {image: url})
    _log_edit(staff, parent, before, db)
    return changed


async def _parent_to_manage(
    user_id: str, parent_id: uuid.UUID, db: AsyncSession, *, lock: bool
) -> LeagueParentEvents:
    """
    The League Parent, once the account may manage it.

    ::param lock row-lock it, which also keeps new divisions from joining it meanwhile
    """

    await permissions.require_staff_action(user_id, "manage_league_parent", db)
    query = select(LeagueParentEvents).where(LeagueParentEvents.id == parent_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    parent = await db.scalar(query)
    if parent is None:
        raise NotFound("League parent not found.")
    return parent


async def _checked(
    sent: ReadForm[LeagueParentForm], db: AsyncSession, *, parent: LeagueParentEvents | None
) -> _Facts:
    """
    What the form sets, refused with every problem at once.

    ::param parent the one it edits, or None for a new one, which needs a name, game and league type
    """

    problems = FieldProblems()
    form = sent.fields_reporting(problems, UNUSABLE_VALUE)
    given = form.model_fields_set
    facts: _Facts = {}
    if parent is None or "name" in given:
        with problems.gathering():
            facts["name"] = await _free_name(form.name, parent, db)
    if parent is None or "game" in given:
        with problems.gathering():
            facts["game"] = (await lookups.game_by_key(form.game, db)).name
            if parent is not None and facts["game"] != parent.game:
                await _require_can_move(parent, facts["game"], db)
    if parent is None or "league_type" in given:
        with problems.gathering():
            league_type = league_type_columns(form.league_type)
            facts["is_hs"], facts["is_college"] = league_type["is_hs"], league_type["is_college"]
    if "verified" in given:
        with problems.gathering():
            facts["verified"] = required(
                form.verified, "verified", "Say whether the league parent is verified."
            )
    if "seo_title" in given:
        facts["seo_title"] = form.seo_title or None
    if "seo_description" in given:
        facts["seo_description"] = form.seo_description or None
    problems.raise_if_any()
    return facts


async def _free_name(name: str | None, parent: LeagueParentEvents | None, db: AsyncSession) -> str:
    name = (name or "").strip()
    if not name:
        raise InvalidFields.one("name", "Give the league parent a name.")
    same_name = select(LeagueParentEvents.name).where(
        func.lower(LeagueParentEvents.name) == func.lower(name)
    )
    if parent is not None:
        same_name = same_name.where(LeagueParentEvents.id != parent.id)
    taken = await db.scalar(same_name.limit(1))
    if taken is not None:
        raise InvalidFields.one("name", f'There\'s already a league parent called "{taken}".')
    return name


async def _require_can_move(parent: LeagueParentEvents, game: str, db: AsyncSession) -> None:
    if await _has_divisions(parent, db):
        raise InvalidFields.one(
            "game", "This league parent has divisions, so its game can't change."
        )
    await require_league_path_free(parent.path, game, "league parent", db)


def _free_path(name: str, taken: Collection[str]) -> str:
    return next(path for path in candidate_paths(name, "league") if path not in taken)


def _is_division_of(parent: LeagueParentEvents) -> ColumnElement[bool]:
    return LeagueEvents.group == parent.name


async def _has_divisions(parent: LeagueParentEvents, db: AsyncSession) -> bool:
    return (await db.execute(select(exists().where(_is_division_of(parent))))).scalar_one()


async def _rename(parent: LeagueParentEvents, name: str, db: AsyncSession) -> None:
    """
    Divisions point at their parent by its name, and Postgres refuses one that nobody has. So they
    leave it for the moment it's renamed, which nobody else can see.
    """

    divisions = list(
        await db.scalars(
            update(LeagueEvents)
            .where(_is_division_of(parent))
            .values(group=None)
            .returning(LeagueEvents.event_id)
        )
    )
    parent.name = name
    await db.flush()
    await db.execute(
        update(LeagueEvents).where(LeagueEvents.event_id.in_(divisions)).values(group=name)
    )


def _about(parent: LeagueParentEvents) -> dict[str, str]:
    """Which one it is, for the audit log."""

    return {"league_parent_id": str(parent.id), "name": parent.name}


def _recorded(parent: LeagueParentEvents) -> dict[str, str | int | None]:
    """Everything staff can change, for the audit log."""

    own = event_images.own_images(parent)
    return {
        "name": parent.name,
        "game": parent.game,
        "league_type": league_type_of(parent),
        "verified": parent.verified,
        "seo_title": parent.seo_title,
        "seo_description": parent.seo_description,
        "banner_img": own.get("banner"),
        "header_img": own.get("header"),
    }


def _log_edit(
    staff: LoginClaims, parent: LeagueParentEvents, before: ActionDetails, db: AsyncSession
) -> None:
    """::param before _recorded, from before the edit. One that changed nothing isn't logged."""

    changes = old_and_new(before, _recorded(parent))
    if changes:
        log_staff_action(db, staff, "league_parent_edit", {**_about(parent), **changes})


def _view(parent: LeagueParentEvents) -> LeagueParentOut:
    return LeagueParentOut(
        id=parent.id,
        name=parent.name,
        game=parent.game,
        league_type=league_type_of(parent),
        verified=parent.verified,
        path=parent.path,
        seo_title=parent.seo_title,
        seo_description=parent.seo_description,
        **event_images.shown_parent_images(parent),
    )
