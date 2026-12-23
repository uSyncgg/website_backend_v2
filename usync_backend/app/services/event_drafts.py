import uuid
from datetime import datetime, timedelta
from typing import NamedTuple, TypedDict

from pydantic import ValidationError
from sqlalchemy import ColumnElement, Text, cast, delete, func, select, update
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.errors import Conflict, NotFound
from app.core.results import affected_rows
from app.models.host_data import EventDrafts
from app.models.users import UsersParent
from app.schemas.event_drafts import EventDraftFields, EventDraftForm

# Draft Events (GLOSSARY.md). Only the account that started a draft can see or change it, and
# saving never checks more than each field on its own: the rest waits until it's published.

MAX_DRAFTS_PER_ACCOUNT = 10
RETENTION_DAYS = 30


class DraftEventView(TypedDict):
    id: uuid.UUID
    form: EventDraftFields
    createdAt: datetime
    updatedAt: datetime


async def start_draft(user_id: str, form: EventDraftForm, db: AsyncSession) -> DraftEventView:
    owner_id = uuid.UUID(user_id)
    # Locked so drafts started at the same time can't all pass the count.
    account = await db.scalar(
        select(UsersParent.id).where(UsersParent.id == owner_id).with_for_update(key_share=True)
    )
    # Someone can log in before finishing their Account Sign-up.
    if account is None:
        raise NotFound("Profile not completed.")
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


async def delete_expired(db: AsyncSession) -> int:
    """
    Deletes drafts last edited more than 30 days ago (the background sweeper; the caller commits).
    """

    cutoff = clock.now() - timedelta(days=RETENTION_DAYS)
    return affected_rows(
        await db.execute(delete(EventDrafts).where(EventDrafts.updated_at < cutoff))
    )


def _owned(user_id: str, draft_id: uuid.UUID) -> tuple[ColumnElement[bool], ...]:
    return EventDrafts.id == draft_id, EventDrafts.user_id == uuid.UUID(user_id)


def _not_found() -> NotFound:
    return NotFound("Draft event not found.")


class _Changes(NamedTuple):
    filled_in: dict[str, object]
    # The keys sent as null.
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


def _readable(form: dict[str, object]) -> EventDraftFields:
    """The form without values saved before a field's limits changed, so its draft still opens."""

    try:
        return EventDraftFields.model_validate(form)
    except ValidationError as error:
        outdated = {problem["loc"][0] for problem in error.errors()}
        return EventDraftFields.model_validate(
            {key: value for key, value in form.items() if key not in outdated}
        )
