import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import LoginClaims
from app.models.admin import AdminAuditLog, MoneyRecord


def log_staff_action(
    db: AsyncSession, staff: LoginClaims, action: str, details: MoneyRecord
) -> None:
    """Adds what uSync staff did to the admin audit log. The caller commits it with the change."""

    db.add(
        AdminAuditLog(
            admin_id=uuid.UUID(staff["sub"]),
            admin_email=staff.get("email") or "",
            action=action,
            details=details,
        )
    )
