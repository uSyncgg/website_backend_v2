import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import NamedTuple, TypedDict

from fastapi import UploadFile
from openai import AsyncOpenAI
from sqlalchemy import (
    ColumnElement,
    SQLColumnExpression,
    Text,
    and_,
    case,
    cast,
    delete,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from supabase import AsyncClient

from app.core import clock
from app.core.dependencies import AfterCommit
from app.core.errors import (
    AllProblems,
    Conflict,
    FieldError,
    FieldProblems,
    InvalidFields,
    NotFound,
)
from app.models.host_data import EventDrafts
from app.schemas.addresses import AddressPickIn, PickedAddressFields
from app.schemas.event_drafts import (
    EventDraftForm,
    HostedDraftFields,
    ListedDraftFields,
    SavedDraftFields,
    SharedDraftFields,
)
from app.schemas.event_images import OwnImagesOut
from app.schemas.form_reading import read_form
from app.services import (
    brackets,
    event_editing,
    event_images,
    event_posting,
    lan_address,
    listed_publishing,
)
from app.services.account_lock import lock_account
from app.services.address_lookup import HOSTS_COUNTRIES
from app.services.event_identity import EventAndBracket, PublishedEventView, published_view
from app.services.event_images import ChangedImages, EventFile, EventImage

# Draft Events (GLOSSARY.md). Only the account that started a draft can see or change it, and
# saving never checks more than each field on its own: the rest waits until it's published.

MAX_DRAFTS_PER_ACCOUNT = 10
RETENTION_DAYS = 30
# Where the form keeps the URL of each image.
_IMAGE_KEYS: dict[EventImage, str] = {"banner": "bannerImg", "header": "headerImg"}


class DraftEventView(TypedDict):
    id: uuid.UUID
    form: SavedDraftFields
    createdAt: datetime
    updatedAt: datetime


class DraftProblemsView(TypedDict):
    errors: list[FieldError]
    refusals: list[str]


class PublishedDraftView(PublishedEventView):
    bracketPublicId: str | None


async def start_draft(user_id: str, form: EventDraftForm, db: AsyncSession) -> DraftEventView:
    owner_id = uuid.UUID(user_id)
    # Or drafts started at the same time could all pass the count.
    await lock_account(owner_id, db)
    drafts = (
        await db.execute(
            select(func.count()).select_from(EventDrafts).where(EventDrafts.user_id == owner_id)
        )
    ).scalar_one()
    if drafts >= MAX_DRAFTS_PER_ACCOUNT:
        raise Conflict(
            f"You can have up to {MAX_DRAFTS_PER_ACCOUNT} draft events."
            " Publish or delete one to start another."
        )
    draft = EventDrafts(user_id=owner_id, form=_changes(form).filled_in)
    db.add(draft)
    await db.commit()
    return _view(draft)


async def list_drafts(user_id: str, db: AsyncSession) -> list[DraftEventView]:
    """The account's drafts, newest edit first."""

    drafts = await db.scalars(
        select(EventDrafts)
        .where(EventDrafts.user_id == uuid.UUID(user_id))
        .order_by(EventDrafts.updated_at.desc(), EventDrafts.id)
    )
    return [_view(draft) for draft in drafts]


async def get_draft(user_id: str, draft_id: uuid.UUID, db: AsyncSession) -> DraftEventView:
    return _view(await _own_draft(user_id, draft_id, db))


async def save_draft(
    user_id: str, draft_id: uuid.UUID, form: EventDraftForm, db: AsyncSession
) -> DraftEventView:
    """
    Replaces the fields the form sets, clears the ones it sets to null and keeps the rest. A
    changed address loses the match picked for the old one, but keeps its timezone, which says what
    local time the start is.
    """

    kept: SQLColumnExpression[dict[str, object]] = EventDrafts.form
    if "address" in form.model_fields_set:
        same_address = EventDrafts.form["address"].astext.is_not_distinct_from(form.address)
        match_timezone = func.jsonb_strip_nulls(
            func.jsonb_build_object(
                "timezone", EventDrafts.form[(lan_address.MATCH_KEY, "timezone")]
            )
        )
        without_match = kept.op("-")(cast(lan_address.MATCH_KEY, Text)).op("||")(match_timezone)
        kept = case((same_address, kept), else_=without_match)
    return await _merge(user_id, draft_id, _changes(form), db, onto=kept)


async def pick_address(
    user_id: str, draft_id: uuid.UUID, picked: AddressPickIn, db: AsyncSession
) -> DraftEventView:
    """
    Saves an address with the match picked for it, looked up again by its reference. It replaces a
    city, state and timezone entered by hand, and the start stays the same local time. Refused if
    the address or any of those three changed during the lookup, as the pick would undo that.
    """

    # Before the lookup, so nobody spends uSync's turns on a draft that isn't theirs.
    before = (await _own_draft(user_id, draft_id, db)).form
    # So no transaction stays open during it.
    await db.commit()
    match = await lan_address.pick(picked.reference, HOSTS_COUNTRIES)
    draft = await _lock_draft(user_id, draft_id, db)
    if not lan_address.same_entered(before, draft.form):
        raise Conflict("The address changed while this match was being saved. Pick it again.")
    fields = PickedAddressFields(
        address=picked.address, address_match=match, city=None, state=None, timezone=None
    )
    changes = _changes(fields)
    saved = _readable(draft)
    starts_at = lan_address.start_in_timezone(
        saved.starts_at, lan_address.timezone_of(saved), match.timezone
    )
    if starts_at != saved.starts_at:
        changes.filled_in.update(_changes(EventDraftForm(starts_at=starts_at)).filled_in)
    return await _merge(user_id, draft_id, changes, db, onto=EventDrafts.form)


async def upload_image(
    user_id: str,
    draft_id: uuid.UUID,
    image: EventImage,
    file: UploadFile,
    db: AsyncSession,
    openai: AsyncOpenAI,
    after_commit: AfterCommit,
) -> OwnImagesOut:
    """
    Replaces one of the draft's images. If the draft is published meanwhile, its event gets it, as
    long as the host could still change the event's images.
    """

    await _own_draft(user_id, draft_id, db)

    async def save(url: str) -> ChangedImages:
        draft = await _lock_draft_if_any(user_id, draft_id, db)
        if draft is not None:
            return _set_image(draft, image, url)
        try:
            return await event_editing.set_image(user_id, str(draft_id), image, url, db)
        except NotFound as error:
            raise _not_found() from error

    return await event_images.replace_image(image, file, draft_id, save, db, openai, after_commit)


async def remove_image(
    user_id: str,
    draft_id: uuid.UUID,
    image: EventImage,
    db: AsyncSession,
    after_commit: AfterCommit,
) -> OwnImagesOut:
    draft = await _lock_draft(user_id, draft_id, db)
    return await event_images.commit_change(_set_image(draft, image, None), db, after_commit)


async def delete_draft(
    user_id: str, draft_id: uuid.UUID, db: AsyncSession, supabase: AsyncClient
) -> None:
    deleted = await _delete(and_(*_owned(user_id, draft_id)), db)
    if not deleted.total:
        raise _not_found()
    await db.commit()
    await event_images.delete_files(deleted.files, supabase)


async def delete_all(user_id: uuid.UUID, db: AsyncSession) -> list[EventFile]:
    """
    Deletes the account's drafts as the account goes. The caller commits.

    ::return their files, for event_images.delete_files once that's committed
    """

    return (await _delete(EventDrafts.user_id == user_id, db)).files


async def find_problems(user_id: str, draft_id: uuid.UUID, db: AsyncSession) -> DraftProblemsView:
    """
    Everything that would stop the draft from being published now, except a name refused by
    moderation, or a wallet that can't pay its guarantee.
    """

    draft = await _own_draft(user_id, draft_id, db)
    problems = AllProblems()
    try:
        await _check(user_id, draft, db, problems)
        found: DraftProblemsView = {"errors": [], "refusals": []}
    except InvalidFields as refused:
        found = {"errors": refused.errors, "refusals": problems.refusals}
    # If the draft was published meanwhile, its event may have counted toward the event limit.
    await _own_draft(user_id, draft_id, db)
    return found


async def publish(
    user_id: str,
    draft_id: uuid.UUID,
    db: AsyncSession,
    openai: AsyncOpenAI,
    after_commit: AfterCommit,
) -> PublishedDraftView:
    """
    Turns the draft into an event with the same id. If anything about it is refused, nothing is
    created and the draft stays as it was.
    """

    # For the event limit. Before the draft's lock, as lock_account says.
    await lock_account(uuid.UUID(user_id), db)
    # Locked, so publishing it twice at once can't make two events.
    draft = await _lock_draft(user_id, draft_id, db)
    create = await _check(user_id, draft, db, FieldProblems())
    created = await create(openai)
    event_images.set_images(created.event, _images_of(draft))
    await db.delete(draft)
    published: PublishedDraftView = {
        **published_view(created.event),
        "bracketPublicId": created.bracket.public_id if created.bracket else None,
    }
    await db.commit()
    after_commit.listing_caches.clear()
    return published


async def _check(
    user_id: str, draft: EventDrafts, db: AsyncSession, problems: FieldProblems
) -> Callable[[AsyncOpenAI], Awaitable[EventAndBracket]]:
    """
    Refuses a draft that can't be published. Creates nothing itself, so that finding a draft's
    problems and publishing it can't check different things.

    ::return creates the draft's event, in the same transaction
    """

    form = draft.form
    if form.get("hosting") == "listed":
        listed_form = _usable(ListedDraftFields, listed_publishing.fitting_fields(form), problems)
        listed = await listed_publishing.check_listed_event(
            user_id, listed_form, db, problems=problems
        )

        async def create_listed(openai: AsyncOpenAI) -> EventAndBracket:
            event = await listed_publishing.publish_listed_event(
                listed_form, listed, db, openai, event_id=draft.id
            )
            return EventAndBracket(event, None)

        return create_listed
    if form.get("hosting") == "hosted":
        hosted_form = _usable(HostedDraftFields, brackets.fitting_fields(form), problems)
        hosted = await brackets.check_hosted_event(user_id, hosted_form, db, problems=problems)

        async def create_hosted(openai: AsyncOpenAI) -> EventAndBracket:
            bracket = await brackets.publish_hosted_event(
                hosted_form, hosted, db, openai, event_id=draft.id, registration_open=True
            )
            return EventAndBracket(bracket.event, bracket)

        return create_hosted
    raise event_posting.refusal_without_hosting(
        _usable(SharedDraftFields, form, problems), problems
    )


class DeletedDrafts(NamedTuple):
    total: int
    # For event_images.delete_files, once the caller commits.
    files: list[EventFile]


async def delete_expired(db: AsyncSession) -> DeletedDrafts:
    """
    Deletes drafts last edited more than 30 days ago (the background sweeper; the caller commits).
    """

    cutoff = clock.now() - timedelta(days=RETENTION_DAYS)
    # Skips drafts being saved or published. The sweeper may hold the wallet a publish is waiting
    # for, so waiting for its draft would deadlock.
    expired = (
        select(EventDrafts.id)
        .where(EventDrafts.updated_at < cutoff)
        .with_for_update(skip_locked=True)
    )
    return await _delete(EventDrafts.id.in_(expired), db)


async def _delete(condition: ColumnElement[bool], db: AsyncSession) -> DeletedDrafts:
    deleted = (await db.scalars(delete(EventDrafts).where(condition).returning(EventDrafts))).all()
    files = [
        file
        for draft in deleted
        for file in event_images.own_files(draft.id, _images_of(draft).values())
    ]
    return DeletedDrafts(len(deleted), files)


async def _own_draft(user_id: str, draft_id: uuid.UUID, db: AsyncSession) -> EventDrafts:
    draft = await db.scalar(select(EventDrafts).where(*_owned(user_id, draft_id)))
    if draft is None:
        raise _not_found()
    return draft


async def _lock_draft(user_id: str, draft_id: uuid.UUID, db: AsyncSession) -> EventDrafts:
    draft = await _lock_draft_if_any(user_id, draft_id, db)
    if draft is None:
        raise _not_found()
    return draft


async def _lock_draft_if_any(
    user_id: str, draft_id: uuid.UUID, db: AsyncSession
) -> EventDrafts | None:
    draft: EventDrafts | None = await db.scalar(
        select(EventDrafts)
        .where(*_owned(user_id, draft_id))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return draft


def _set_image(draft: EventDrafts, image: EventImage, url: str | None) -> ChangedImages:
    """Changes one of a locked draft's images. The caller commits."""

    before = _images_of(draft).get(image)
    form = {key: value for key, value in draft.form.items() if key != _IMAGE_KEYS[image]}
    draft.form = form if url is None else form | {_IMAGE_KEYS[image]: url}
    return ChangedImages(
        event_images.images_out(_images_of(draft)),
        event_images.own_files(draft.id, [before] if before else []),
        is_published=False,
    )


def _images_of(draft: EventDrafts) -> dict[EventImage, str]:
    # An old draft can hold links from when the form took them, which were never moderated.
    return event_images.uploaded_images(
        draft.id, {image: draft.form.get(key) for image, key in _IMAGE_KEYS.items()}
    )


def _owned(user_id: str, draft_id: uuid.UUID) -> tuple[ColumnElement[bool], ...]:
    return EventDrafts.id == draft_id, EventDrafts.user_id == uuid.UUID(user_id)


def _not_found() -> NotFound:
    return NotFound("Draft event not found.")


class _Changes(NamedTuple):
    filled_in: dict[str, object]
    cleared: list[str]


def _changes(form: EventDraftForm | PickedAddressFields) -> _Changes:
    sent = form.model_dump(mode="json", by_alias=True, exclude_unset=True)
    return _Changes(
        filled_in={key: value for key, value in sent.items() if value is not None},
        cleared=[key for key, value in sent.items() if value is None],
    )


async def _merge(
    user_id: str,
    draft_id: uuid.UUID,
    changes: _Changes,
    db: AsyncSession,
    *,
    onto: SQLColumnExpression[dict[str, object]],
) -> DraftEventView:
    # Merged by Postgres, so two saves at once can't undo each other's fields.
    merged = onto.op("||")(cast(changes.filled_in, JSONB))
    draft = await db.scalar(
        update(EventDrafts)
        .where(*_owned(user_id, draft_id))
        .values(form=merged.op("-")(cast(changes.cleared, ARRAY(Text))))
        .returning(EventDrafts)
        .execution_options(populate_existing=True)
    )
    if draft is None:
        raise _not_found()
    await db.commit()
    return _view(draft)


def _view(draft: EventDrafts) -> DraftEventView:
    return {
        "id": draft.id,
        "form": _readable(draft),
        "createdAt": draft.created_at,
        "updatedAt": draft.updated_at,
    }


def _readable(draft: EventDrafts) -> SavedDraftFields:
    """
    The form without values saved before a field's limits changed, so its draft still opens, or
    image links from before images were uploaded.
    """

    fields = {key: value for key, value in draft.form.items() if key not in _IMAGE_KEYS.values()}
    images = {_IMAGE_KEYS[image]: url for image, url in _images_of(draft).items()}
    return read_form(SavedDraftFields, fields | images).usable_fields()


def _usable[Fields: SharedDraftFields](
    kind: type[Fields], form: dict[str, object], problems: FieldProblems
) -> Fields:
    """The kind of event's fields from the form. Values saved under older limits are problems."""

    return read_form(kind, form).fields_reporting(
        problems, "The saved {field} isn't accepted any more. Enter it again."
    )
