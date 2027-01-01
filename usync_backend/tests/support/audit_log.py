from sqlalchemy import select

from app.core.db import AsyncSessionLocal
from app.models.admin import AdminAuditLog
from tests.support.accounts import Account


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


async def logged_details(action: str, staff: Account) -> dict[str, object]:
    """What the audit log says of the one time it was done, which the staff member did."""

    [(email, details)] = await staff_actions_logged(action)
    assert email == staff.email
    assert isinstance(details, dict)
    return details


async def staff_changes_by(staff: Account) -> list[tuple[str, object]]:
    """Every change the staff member made, under any name, oldest first. Not the pages it opened."""

    async with AsyncSessionLocal() as db:
        rows = await db.scalars(
            select(AdminAuditLog)
            .where(AdminAuditLog.admin_email == staff.email)
            .where(AdminAuditLog.action.not_like("view:%"))
            .order_by(AdminAuditLog.id)
        )
        return [(row.action, row.details) for row in rows]
