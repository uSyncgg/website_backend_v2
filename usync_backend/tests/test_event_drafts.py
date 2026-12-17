import asyncio
import uuid

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError

from app.core.db import AsyncSessionLocal
from app.models.host_data import EventDrafts
from app.models.users import UsersParent
from tests.support.accounts import Account, create_account

# What the database stores and refuses in `event_drafts`.


async def add_draft_event(owner: Account) -> uuid.UUID:
    async with AsyncSessionLocal.begin() as db:
        draft = EventDrafts(user_id=owner.id, form={"hosting": "listed", "name": "Weekend"})
        db.add(draft)
        await db.flush()
        return draft.id


async def load(draft_id: uuid.UUID) -> EventDrafts:
    async with AsyncSessionLocal() as db:
        return await db.get_one(EventDrafts, draft_id)


async def test_a_draft_event_keeps_its_unfinished_form_and_owner():
    owner = await create_account("host")

    draft = await load(await add_draft_event(owner))

    assert str(draft.user_id) == str(owner.id)
    assert draft.form == {"hosting": "listed", "name": "Weekend"}
    assert draft.updated_at == draft.created_at


async def test_any_edit_updates_when_a_draft_event_was_last_edited():
    draft_id = await add_draft_event(await create_account("host"))
    saved = await load(draft_id)
    await asyncio.sleep(0.01)

    # Raw SQL, so it's the database that keeps the time and not the model.
    async with AsyncSessionLocal.begin() as db:
        await db.execute(text("""UPDATE event_drafts SET form = '{"name": "Weekend Cup"}'"""))

    edited = await load(draft_id)
    assert edited.updated_at > saved.updated_at
    assert edited.created_at == saved.created_at


async def test_deleting_an_account_deletes_its_draft_events():
    owner = await create_account("host")
    other_draft_id = await add_draft_event(await create_account("host"))
    await add_draft_event(owner)

    async with AsyncSessionLocal.begin() as db:
        await db.execute(delete(UsersParent).where(UsersParent.id == owner.id))

    async with AsyncSessionLocal() as db:
        assert (await db.scalars(select(EventDrafts.id))).all() == [other_draft_id]


@pytest.mark.parametrize(
    ("form", "rule"),
    [("[]", "ck_event_drafts_form"), ("null", "ck_event_drafts_form"), (None, "null value")],
)
async def test_a_form_has_to_be_an_object(form: str | None, rule: str):
    owner = await create_account("host")

    with pytest.raises(IntegrityError, match=rule):
        async with AsyncSessionLocal.begin() as db:
            await db.execute(
                text(
                    "INSERT INTO event_drafts (id, user_id, form)"
                    " VALUES (gen_random_uuid(), :owner, CAST(:form AS jsonb))"
                ),
                {"owner": owner.id, "form": form},
            )
