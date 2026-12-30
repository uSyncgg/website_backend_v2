from sqlalchemy import select

from app.core.db import AsyncSessionLocal
from app.models.admin import AdminAuditLog


async def staff_actions_logged(action: str) -> list[tuple[str, object]]:
    """
    Each time staff did the action, from the admin audit log: who (by email), and the details, oldest
    first.
    """

    async with AsyncSessionLocal() as db:
        rows = await db.scalars(
            select(AdminAuditLog).where(AdminAuditLog.action == action).order_by(AdminAuditLog.id)
        )
        return [(row.admin_email, row.details) for row in rows]
