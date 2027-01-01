from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import LoginClaims
from app.models.admin import AdminAuditLog
from app.models.brackets import BracketEvents
from app.services.admin_audit import log_staff_action
from app.services.event_identity import facts_of

# Throwing a published bracket away leaves nothing in its event's rows to say it was ever Live, so
# the admin audit log is the only record, and these rows must never be purged. Writing and reading
# it are both here, so they can't disagree on what it's called or which id it's kept under.

_BY_STAFF = "event_bracket_reset"
# Named apart, so what a host did never reads as uSync staff's.
_BY_HOST = "event_bracket_reset_by_host"


@dataclass(frozen=True)
class ResetBy:
    """
    Who throws a published bracket away.

    ::param as_staff whether only being uSync staff lets them
    """

    account: LoginClaims
    as_staff: bool


def record_published_reset(by: ResetBy, event: BracketEvents, db: AsyncSession) -> None:
    """The caller commits it with the reset."""

    # The log keeps an email after its account is deleted, which is meant for staff, not hosts.
    account: LoginClaims = by.account if by.as_staff else {"sub": by.account["sub"]}
    log_staff_action(
        db,
        account,
        _BY_STAFF if by.as_staff else _BY_HOST,
        {"event_id": event.public_id, "event_name": facts_of(event).name},
    )


async def had_published_reset(event: BracketEvents, db: AsyncSession) -> bool:
    """Whether a published bracket of the event was ever thrown away."""

    found = await db.scalar(
        select(AdminAuditLog.id)
        .where(AdminAuditLog.action.in_((_BY_STAFF, _BY_HOST)))
        .where(AdminAuditLog.details["event_id"].astext == event.public_id)
        .limit(1)
    )
    return found is not None
