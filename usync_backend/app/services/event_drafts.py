import uuid
from collections.abc import Mapping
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
from app.core.errors import Conflict, FieldProblems, NotFound
from app.models.host_data import EventDrafts, Events, Hosting
from app.schemas.addresses import AddressPickIn, PickedAddressFields
from app.schemas.event_drafts import (
    DraftImagesOut,
    EventDraftForm,
    HostedDraftFields,
    ListedDraftFields,
    SavedDraftFields,
    SharedDraftFields,
)
from app.schemas.form_reading import read_form
from app.services import brackets, event_images, event_posting, lan_address, listed_publishing
from app.services.account_lock import lock_account
from app.services.event_identity import lock_whole_events, path_of
from app.services.event_images import EventFile, EventImage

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


class PublishedEventView(TypedDict):
    id: uuid.UUID
    hosting: Hosting
    path: str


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
    draft = await db.scalar(select(EventDrafts).where(*_owned(user_id, draft_id)))
    if draft is None:
        raise _not_found()
    return _view(draft)


async def save_draft(
    user_id: str, draft_id: uuid.UUID, form: EventDraftForm, db: AsyncSession
) -> DraftEventView:
    """
    Replaces the fields the form sets, clears the ones it sets to null and keeps the rest. A
    changed address loses the match picked for the old one.
    """

    kept: SQLColumnExpression[dict[str, object]] = EventDrafts.form
    if "address" in form.model_fields_set:
        same_address = EventDrafts.form["address"].astext.is_not_distinct_from(form.address)
        kept = case((same_address, kept), else_=kept.op("-")(cast(lan_address.MATCH_KEY, Text)))
    return await _merge(user_id, draft_id, _changes(form), db, onto=kept)


async def pick_address(
    user_id: str, draft_id: uuid.UUID, picked: AddressPickIn, db: AsyncSession
) -> DraftEventView:
    """
    Saves an address with the match picked for it, looked up again by its reference. It replaces a
    city, state and timezone entered by hand.
    """

    # Before the lookup, so nobody spends uSync's turns on a draft that isn't theirs.
    await get_draft(user_id, draft_id, db)
    # So no transaction stays open during it.
    await db.commit()
    match = await lan_address.pick(picked.reference)
    fields = PickedAddressFields(
        address=picked.address, address_match=match, city=None, state=None, timezone=None
    )
    return await _merge(user_id, draft_id, _changes(fields), db, onto=EventDrafts.form)


async def upload_image(
    user_id: str,
    draft_id: uuid.UUID,
    image: EventImage,
    file: UploadFile,
    db: AsyncSession,
    supabase: AsyncClient,
    openai: AsyncOpenAI,
) -> DraftImagesOut:
    """Replaces one of the draft's images. If the draft is published meanwhile, its event gets it."""

    await get_draft(user_id, draft_id, db)
    images: dict[EventImage, str] = {}

    async def save(url: str) -> list[EventFile]:
        draft = await _lock_draft(user_id, draft_id, db)
        if draft is not None:
            replaced = _set_image(draft, image, url)
            images.update(_images_of(draft))
            return replaced
        published = await lock_whole_events(
            and_(Events.id == draft_id, Events.user_id == uuid.UUID(user_id)), db
        )
        if not published:
            raise _not_found()
        event = published[0].event
        replaced = event_images.set_images(event, {image: url})
        images.update(
            event_images.uploaded_images(
                draft_id, {"banner": event.banner_img, "header": event.header_img}
            )
        )
        return replaced

    await event_images.replace_image(image, file, draft_id, save, db, supabase, openai)
    return _images_view(images)


async def remove_image(
    user_id: str, draft_id: uuid.UUID, image: EventImage, db: AsyncSession, supabase: AsyncClient
) -> DraftImagesOut:
    draft = await _lock_draft(user_id, draft_id, db)
    if draft is None:
        raise _not_found()
    removed = _set_image(draft, image, None)
    images = _images_view(_images_of(draft))
    await db.commit()
    await event_images.delete_files(removed, supabase)
    return images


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


async def publish(
    user_id: str, draft_id: uuid.UUID, db: AsyncSession, openai: AsyncOpenAI
) -> PublishedEventView:
    """
    Turns the draft into an event with the same id. If anything about it is refused, nothing is
    created and the draft stays as it was.
    """

    # The event limit needs this lock too, but lock_account has to come before the draft's.
    await lock_account(uuid.UUID(user_id), db)
    # Locked, so publishing it twice at once can't make two events.
    draft = await _lock_draft(user_id, draft_id, db)
    if draft is None:
        raise _not_found()
    event = await _create_event(user_id, draft, db, openai)
    event_images.set_images(event, _images_of(draft))
    await db.delete(draft)
    published = _published_view(event)
    await db.commit()
    return published


async def _create_event(
    user_id: str, draft: EventDrafts, db: AsyncSession, openai: AsyncOpenAI
) -> Events:
    form = draft.form
    problems = FieldProblems()
    if form.get("hosting") == "listed":
        return await listed_publishing.publish_listed_event(
            user_id,
            _usable(ListedDraftFields, listed_publishing.fitting_fields(form), problems),
            db,
            openai,
            event_id=draft.id,
            problems=problems,
        )
    if form.get("hosting") == "hosted":
        hosted = await brackets.publish_hosted_event(
            user_id,
            _usable(HostedDraftFields, brackets.fitting_fields(form), problems),
            db,
            openai,
            event_id=draft.id,
            problems=problems,
            registration_open=True,
        )
        return hosted.event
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


async def _lock_draft(user_id: str, draft_id: uuid.UUID, db: AsyncSession) -> EventDrafts | None:
    draft: EventDrafts | None = await db.scalar(
        select(EventDrafts)
        .where(*_owned(user_id, draft_id))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return draft


def _set_image(draft: EventDrafts, image: EventImage, url: str | None) -> list[EventFile]:
    """Changes one of a locked draft's images, and returns the files it no longer uses."""

    before = _images_of(draft).get(image)
    form = {key: value for key, value in draft.form.items() if key != _IMAGE_KEYS[image]}
    draft.form = form if url is None else form | {_IMAGE_KEYS[image]: url}
    return event_images.own_files(draft.id, [before] if before else [])


def _images_of(draft: EventDrafts) -> dict[EventImage, str]:
    # An old draft can hold links from when the form took them, which were never moderated.
    return event_images.uploaded_images(
        draft.id, {image: draft.form.get(key) for image, key in _IMAGE_KEYS.items()}
    )


def _images_view(images: Mapping[EventImage, str]) -> DraftImagesOut:
    return DraftImagesOut(banner_img=images.get("banner"), header_img=images.get("header"))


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


def _published_view(event: Events) -> PublishedEventView:
    if event.hosting is None:
        raise ValueError(f"Event {event.id} was published with no hosting")
    return {"id": event.id, "hosting": event.hosting, "path": path_of(event)}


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
