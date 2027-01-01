import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import TypedDict

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.results import affected_rows
from app.models.brackets import BracketEvents, NotificationData, Notifications, NotificationType
from app.models.games import Games
from app.services.event_identity import EventAndBracket, facts_of
from app.services.event_page_paths import own_event_page_path

# Account notifications for the navbar bell. Team invites aren't stored here (they're their own
# table and shown alongside); these are everything else: NotificationType lists them.
#
# Each user reads only their own rows. The browser gets them live over Supabase Realtime (the
# notifications_select_own RLS policy), and through GET /notifications on load. Reading or
# dismissing one marks it read; read notifications are deleted 90 days later.
#
# Helpers here only add rows to the session; the caller commits with the rest of its change.

NOTIFICATION_LIMIT = 50
RETENTION_DAYS = 90


class NotificationView(TypedDict):
    id: str
    type: NotificationType
    data: NotificationData
    read: bool
    created_at: datetime


def notify(
    db: AsyncSession,
    account_ids: Iterable[uuid.UUID | str | None],
    type_: NotificationType,
    data: NotificationData,
) -> None:
    for account_id in {str(a) for a in account_ids if a}:
        db.add(Notifications(id=uuid.uuid4(), account_id=account_id, type=type_, data=data))


def about_bracket(bracket: BracketEvents) -> NotificationData:
    """
    What a notification about an event's bracket says of its event. With no event_path, the site
    links to the bracket by its id, even for a listed LAN, whose Event Page doesn't show a draft.
    """

    return {"event_id": bracket.public_id, "event_name": facts_of(bracket).name}


async def about_event(target: EventAndBracket, db: AsyncSession) -> NotificationData:
    """
    What a notification says of its event, unless it's about its bracket (about_bracket). A listed
    one's has its Event Page's site path too: only a bracket has a page under its id, and a league's
    path needs its game, which the site can't tell.
    """

    event = target.event
    about: NotificationData = {"event_id": target.public_id, "event_name": target.name}
    if event.hosting != "listed":
        return about
    game = await db.scalar(select(Games.name).where(Games.id == event.game_id))
    return {**about, "event_path": own_event_page_path(event, game=game)}


async def list_notifications(user_id: str, db: AsyncSession) -> list[NotificationView]:
    rows = (
        (
            await db.execute(
                select(Notifications)
                .where(Notifications.account_id == user_id)
                .order_by(Notifications.created_at.desc())
                .limit(NOTIFICATION_LIMIT)
            )
        )
        .scalars()
        .all()
    )

    return [
        {
            "id": str(n.id),
            "type": n.type,
            "data": n.data,
            "read": n.read,
            "created_at": n.created_at,
        }
        for n in rows
    ]


async def mark_read(
    user_id: str, ids: list[uuid.UUID] | None, db: AsyncSession
) -> list[NotificationView]:
    """
    Marks the given notifications (or all of them when `ids` is None) as read.
    """

    query = (
        update(Notifications)
        .where(Notifications.account_id == user_id)
        .where(Notifications.read.is_(False))
        .values(read=True, read_at=clock.now())
    )

    if ids is not None:
        query = query.where(Notifications.id.in_(ids))

    await db.execute(query)
    await db.commit()

    return await list_notifications(user_id, db)


async def delete_old_read(db: AsyncSession) -> int:
    """
    Deletes notifications read more than 90 days ago (the background sweeper; the caller commits).
    """

    cutoff = clock.now() - timedelta(days=RETENTION_DAYS)
    result = await db.execute(
        delete(Notifications)
        .where(Notifications.read.is_(True))
        .where(Notifications.read_at < cutoff)
    )
    return affected_rows(result)
