import uuid
from typing import TypedDict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.host_data import Events
from app.models.users import Profiles
from app.schemas.users import ProfileSummary
from app.services.naming import profile_summary


class PageHostFacts(TypedDict):
    """The fields of PageHost."""

    host: ProfileSummary | None
    has_owner: bool


async def page_host(event_id: uuid.UUID, db: AsyncSession) -> PageHostFacts:
    """
    Who the page of an event, listed platform or League Parent shows as its host. Only for pages:
    lists can be cached, and would keep a host's old name or deleted profile.
    """

    owner_id, host = (
        (
            await db.execute(
                select(Events.user_id, Profiles)
                .outerjoin(Profiles, Profiles.id == Events.host_profile_id)
                .where(Events.id == event_id)
            )
        )
        .tuples()
        .one()
    )
    return {
        "host": profile_summary(host) if host else None,
        "has_owner": owner_id is not None,
    }
