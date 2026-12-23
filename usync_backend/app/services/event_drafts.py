import uuid
from datetime import datetime, timedelta
from typing import NamedTuple, TypedDict

from openai import AsyncOpenAI
from pydantic import ValidationError
from pydantic.alias_generators import to_snake
from sqlalchemy import ColumnElement, Text, cast, delete, func, select, update
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.errors import Conflict, FieldProblems, NotFound
from app.core.results import affected_rows
from app.models.host_data import EventDrafts, Events, Hosting
from app.schemas.event_drafts import (
    EventDraftFields,
    EventDraftForm,
    HostedDraftFields,
    ListedDraftFields,
    SharedDraftFields,
)
from app.services import brackets, event_posting, listed_publishing
from app.services.account_lock import lock_account

# Draft Events (GLOSSARY.md). Only the account that started a draft can see or change it, and
# saving never checks more than each field on its own: the rest waits until it's published.

MAX_DRAFTS_PER_ACCOUNT = 10
RETENTION_DAYS = 30


class DraftEventView(TypedDict):
    id: uuid.UUID
    form: EventDraftFields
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
    """Replaces the fields the form sets, clears the ones it sets to null and keeps the rest."""

    changes = _changes(form)
    # Merged by Postgres, so two saves at once can't undo each other's fields.
    merged = EventDrafts.form.op("||")(cast(changes.filled_in, JSONB))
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


async def delete_draft(user_id: str, draft_id: uuid.UUID, db: AsyncSession) -> None:
    deleted = await db.scalar(
        delete(EventDrafts).where(*_owned(user_id, draft_id)).returning(EventDrafts.id)
    )
    if deleted is None:
        raise _not_found()
    await db.commit()


async def publish(
    user_id: str, draft_id: uuid.UUID, db: AsyncSession, openai: AsyncOpenAI | None = None
) -> PublishedEventView:
    """
    Turns the draft into an event with the same id. If anything about it is refused, nothing is
    created and the draft stays as it was.
    """

    # The event limit needs this lock too, but lock_account has to come before the draft's.
    await lock_account(uuid.UUID(user_id), db)
    # Locked, so publishing it twice at once can't make two events.
    draft = await db.scalar(select(EventDrafts).where(*_owned(user_id, draft_id)).with_for_update())
    if draft is None:
        raise _not_found()
    event = await _create_event(user_id, draft, db, openai)
    await db.delete(draft)
    published = _published_view(event)
    await db.commit()
    return published


async def _create_event(
    user_id: str, draft: EventDrafts, db: AsyncSession, openai: AsyncOpenAI | None
) -> Events:
    form = draft.form
    problems = FieldProblems()
    if form.get("eventType") == "league":
        problems.add("eventType", "Leagues can't be posted yet.")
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
        if form.get("eventType") != "lan":
            form = {key: value for key, value in form.items() if key != "venue"}
        hosted = await brackets.publish_hosted_event(
            user_id,
            _usable(HostedDraftFields, form, problems),
            db,
            openai,
            event_id=draft.id,
            problems=problems,
            registration_open=True,
        )
        return hosted.event
    event_posting.check_shared(_usable(SharedDraftFields, form, problems), problems)
    problems.add("hosting", "Pick whether uSync hosts this event or only lists it.")
    raise problems.refusal()


async def delete_expired(db: AsyncSession) -> int:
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
    return affected_rows(await db.execute(delete(EventDrafts).where(EventDrafts.id.in_(expired))))


def _owned(user_id: str, draft_id: uuid.UUID) -> tuple[ColumnElement[bool], ...]:
    return EventDrafts.id == draft_id, EventDrafts.user_id == uuid.UUID(user_id)


def _not_found() -> NotFound:
    return NotFound("Draft event not found.")


class _Changes(NamedTuple):
    filled_in: dict[str, object]
    cleared: list[str]


def _changes(form: EventDraftForm) -> _Changes:
    sent = form.model_dump(mode="json", by_alias=True, exclude_unset=True)
    return _Changes(
        filled_in={key: value for key, value in sent.items() if value is not None},
        cleared=[key for key, value in sent.items() if value is None],
    )


def _view(draft: EventDrafts) -> DraftEventView:
    return {
        "id": draft.id,
        "form": _readable(draft.form),
        "createdAt": draft.created_at,
        "updatedAt": draft.updated_at,
    }


def _published_view(event: Events) -> PublishedEventView:
    if event.hosting is None or event.path is None:
        raise ValueError(f"Event {event.id} was published with no hosting or path")
    return {"id": event.id, "hosting": event.hosting, "path": event.path}


def _readable(form: dict[str, object]) -> EventDraftFields:
    """The form without values saved before a field's limits changed, so its draft still opens."""

    return _read(EventDraftFields, form).fields


def _usable[Fields: SharedDraftFields](
    kind: type[Fields], form: dict[str, object], problems: FieldProblems
) -> Fields:
    """The kind of event's fields from the form. Values saved under older limits are problems."""

    read = _read(kind, form)
    for field in read.outdated:
        label = to_snake(field).replace("_", " ")
        problems.add_unusable(field, f"The saved {label} isn't accepted any more. Enter it again.")
    return read.fields


class _Read[Fields: SharedDraftFields](NamedTuple):
    fields: Fields
    # The keys left out because their values break today's limits.
    outdated: list[str]


def _read[Fields: SharedDraftFields](kind: type[Fields], form: dict[str, object]) -> _Read[Fields]:
    try:
        return _Read(kind.model_validate(form), [])
    except ValidationError as error:
        # One value can break several limits, and a list can break one in each item.
        outdated = list(dict.fromkeys(str(problem["loc"][0]) for problem in error.errors()))
        kept = {key: value for key, value in form.items() if key not in outdated}
        return _Read(kind.model_validate(kept), outdated)
