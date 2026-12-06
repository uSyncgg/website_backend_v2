import uuid

from app.core.db import AsyncSessionLocal
from app.services import chat_broadcast


# Must fail. Run by test_setup.py; the file's name keeps it out of normal runs.
async def test_chat_broadcast_the_app_lets_fail():
    async with AsyncSessionLocal.begin() as db:
        chat_broadcast.queue(db, uuid.uuid4(), "message", {})
        await db.connection()
