from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import LoginClaims
from app.models.admin import AdminAuditLog
from app.models.brackets import BracketEvents
from app.services.admin_audit import log_staff_action
from app.services.event_identity import facts_of

# Throwing a published bracket away leaves nothing in its event's rows to say it was ever Live, so
# the staff audit log is the only record, and these rows must never be purged. Writing and reading
# it are both here, so they can't disagree on what it's called or which id it's kept under.

_ACTION = "event_bracket_reset"


def record_published_reset(staff: LoginClaims, event: BracketEvents, db: AsyncSession) -> None:
    """The caller commits it with the reset."""

    log_staff_action(
        db,
        staff,
        _ACTION,
        {"event_id": event.public_id, "event_name": facts_of(event).name},
    )


async def had_published_reset(event: BracketEvents, db: AsyncSession) -> bool:
    """Whether staff ever threw a published bracket of the event away."""

    found = await db.scalar(
        select(AdminAuditLog.id)
        .where(AdminAuditLog.action == _ACTION)
        .where(AdminAuditLog.details["event_id"].astext == event.public_id)
        .limit(1)
    )
    return found is not None
