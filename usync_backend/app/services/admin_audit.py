import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import LoginClaims
from app.models.admin import ActionDetails, AdminAuditLog


def old_and_new(old: ActionDetails, new: ActionDetails) -> dict[str, str | int | None]:
    """
    What an edit changed, for log_staff_action: {old_name: ..., new_name: ...} for each field whose
    value differs, so empty if nothing does.

    ::param old the same fields as `new`, as they were
    """

    changes: dict[str, str | int | None] = {}
    for field, value in new.items():
        if value != old[field]:
            changes |= {f"old_{field}": old[field], f"new_{field}": value}
    return changes


def log_staff_action(
    db: AsyncSession, staff: LoginClaims, action: str, details: ActionDetails
) -> None:
    """Adds what uSync staff did to the admin audit log. The caller commits it with the change."""

    _log(db, staff["sub"], staff.get("email") or "", action, details)


def log_host_action(db: AsyncSession, account_id: str, action: str, details: ActionDetails) -> None:
    """
    log_staff_action, for the little a host does that has to be on record. Without their email, which
    the log would keep after their account is deleted.
    """

    _log(db, account_id, "", action, details)


def _log(
    db: AsyncSession, account_id: str, email: str, action: str, details: ActionDetails
) -> None:
    db.add(
        AdminAuditLog(
            admin_id=uuid.UUID(account_id), admin_email=email, action=action, details=details
        )
    )
