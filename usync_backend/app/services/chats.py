import uuid
from collections.abc import Collection
from datetime import datetime, timedelta
from typing import TypedDict

from better_profanity import profanity  # type: ignore[import-untyped]  # ships no types
from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.models.brackets import BracketEntries, BracketEvents, BracketMatches
from app.models.chat import ChatMembers, ChatMessages, Chats, MatchChats
from app.models.users import Profiles
from app.services import chat_broadcast
from app.services import event_permissions as permissions
from app.services.event_identity import facts_of

# Chats in general (GLOSSARY.md "Chat"): listing a member's open chats, reading and sending
# messages, and marking them read. What's specific to one kind of chat - when a match chat opens
# and closes, who may join it - lives in that kind's module (app.services.match_chats).
#
# Members only: anyone else gets a 403, and once a chat closes everyone gets a 410. Messages are
# plain text, profanity masked (the original is kept for uSync staff only), never edited. Each
# member may send 5 messages in 10 seconds and 20 a minute in a chat; a chat holds at most 1000.
# Sends take the chat's row lock, so the limits are exact even with two tabs sending at once.

MAX_LENGTH = 500
MAX_MESSAGES_PER_CHAT = 1000
STAFF_NAME = "uSync Staff"
RATE_LIMITS = ((10, 5), (60, 20))  # (seconds, messages) per member per chat

profanity.load_censor_words()


class ChatMessageView(TypedDict):
    id: int
    senderProfileId: str | None
    senderName: str | None
    senderRole: str
    body: str
    createdAt: str


class ChatView(TypedDict):
    id: str
    kind: str
    role: str
    title: str
    subtitle: str | None
    eventPublicId: str | None
    matchCode: str | None
    hasUnread: bool
    lastMessageAt: str | None
    closesAt: str | None
    openedAt: str


class MatchTitle(TypedDict):
    title: str
    subtitle: str
    eventPublicId: str
    matchCode: str


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def mask(text: str) -> tuple[str, str | None]:
    """
    (what members see, what was typed if masking changed it).
    """

    masked: str = profanity.censor(text, "*")[:MAX_LENGTH]
    return masked, (text if masked != text else None)


def message_out(
    message: ChatMessages, sender: Profiles | None, chatting_as_staff: Collection[uuid.UUID]
) -> ChatMessageView:
    """::param chatting_as_staff from event_permissions.profiles_chatting_as_staff"""

    if message.sender_profile_id in chatting_as_staff:
        return _message_view(message, None, STAFF_NAME)
    return _message_view(message, message.sender_profile_id, sender.username if sender else None)


def _message_view(
    message: ChatMessages, sender_profile_id: uuid.UUID | None, sender_name: str | None
) -> ChatMessageView:
    return {
        "id": message.id,
        "senderProfileId": str(sender_profile_id) if sender_profile_id else None,
        "senderName": sender_name,
        "senderRole": message.sender_role,
        "body": message.body,
        "createdAt": message.created_at.isoformat(),
    }


async def member_of(user_id: str, chat_id: uuid.UUID, db: AsyncSession) -> ChatMembers:
    """
    The signed-in account's membership of the chat, or a 403. Of several (more than one of its
    profiles in the chat), the one for its acting profile on the match's event.
    """

    members = await permissions.chat_memberships(user_id, chat_id, db)
    if not members:
        raise HTTPException(status_code=403, detail="You're not in this chat.")
    return await permissions.acting_membership(user_id, members, db)


async def open_chat(chat_id: uuid.UUID, db: AsyncSession, lock: bool = False) -> Chats:
    chat = await db.get(Chats, chat_id, with_for_update=lock)
    if chat is None or chat.closed_at is not None:
        raise HTTPException(status_code=410, detail="This chat has closed.")
    return chat


async def post(
    db: AsyncSession,
    chat_id: uuid.UUID,
    body: str,
    sender: ChatMembers | None = None,
    sender_profile: Profiles | None = None,
) -> ChatMessageView:
    """
    Adds a message (a system one when there's no sender) and queues its broadcast for after the
    commit. The caller checks the chat is open and commits.
    """

    masked, original = mask(body) if sender else (body[:MAX_LENGTH], None)
    message = ChatMessages(
        chat_id=chat_id,
        sender_profile_id=sender.profile_id if sender else None,
        sender_role=sender.role if sender else "system",
        body=masked,
        original_body=original,
        created_at=clock.now(),
    )
    db.add(message)
    await db.flush()
    if sender:
        sender.last_read_message_id = message.id
    as_staff = await permissions.profiles_chatting_as_staff(chat_id, db) if sender else ()
    out = message_out(message, sender_profile, as_staff)
    chat_broadcast.queue(db, chat_id, "message", {"message": out})
    return out


def close(db: AsyncSession, chat: Chats) -> None:
    """
    Closes a chat for good and tells anyone listening. The caller commits.
    """

    chat.closed_at = clock.now()
    chat_broadcast.queue(db, chat.id, "closed", {})


# ---- members -------------------------------------------------------------------


async def send(user_id: str, chat_id: uuid.UUID, body: str, db: AsyncSession) -> ChatMessageView:
    me = await member_of(user_id, chat_id, db)
    await open_chat(chat_id, db, lock=True)
    text = body.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Write a message first.")

    now = clock.now()
    for seconds, limit in RATE_LIMITS:
        recent = (
            await db.execute(
                select(func.count())
                .select_from(ChatMessages)
                .where(ChatMessages.chat_id == chat_id)
                .where(ChatMessages.sender_profile_id == me.profile_id)
                .where(ChatMessages.created_at > now - timedelta(seconds=seconds))
            )
        ).scalar_one()
        if recent >= limit:
            raise HTTPException(
                status_code=429,
                detail="You're sending messages too fast. Wait a moment.",
                headers={"Retry-After": str(seconds)},
            )
    total = (
        await db.execute(
            select(func.count()).select_from(ChatMessages).where(ChatMessages.chat_id == chat_id)
        )
    ).scalar_one()
    if total >= MAX_MESSAGES_PER_CHAT:
        raise HTTPException(status_code=409, detail="This chat has reached its message limit.")

    out = await post(db, chat_id, text, me, await db.get(Profiles, me.profile_id))
    await db.commit()
    return out


async def messages(
    user_id: str, chat_id: uuid.UUID, after: int, db: AsyncSession
) -> list[ChatMessageView]:
    """
    The chat's messages after the given id (0 = from the start), oldest first.
    """

    await member_of(user_id, chat_id, db)
    await open_chat(chat_id, db)
    rows = (
        (
            await db.execute(
                select(ChatMessages, Profiles)
                .outerjoin(Profiles, Profiles.id == ChatMessages.sender_profile_id)
                .where(ChatMessages.chat_id == chat_id)
                .where(ChatMessages.id > after)
                .order_by(ChatMessages.id)
                .limit(MAX_MESSAGES_PER_CHAT)
            )
        )
        .tuples()
        .all()
    )
    as_staff = await permissions.profiles_chatting_as_staff(chat_id, db)
    return [message_out(message, sender, as_staff) for message, sender in rows]


async def mark_read(
    user_id: str, chat_id: uuid.UUID, last_message_id: int, db: AsyncSession
) -> None:
    await member_of(user_id, chat_id, db)
    await db.execute(
        update(ChatMembers)
        .where(ChatMembers.chat_id == chat_id)
        .where(ChatMembers.account_id == user_id)
        .values(
            last_read_message_id=func.greatest(
                func.coalesce(ChatMembers.last_read_message_id, 0), last_message_id
            )
        )
    )
    await db.commit()


async def my_chats(
    user_id: str, db: AsyncSession, chat_ids: Collection[uuid.UUID] | None = None
) -> list[ChatView]:
    """
    The signed-in account's open chats, the most recently active first, each with its title and
    whether it has messages they haven't read.
    """

    query = (
        select(Chats, ChatMembers)
        .join(ChatMembers, ChatMembers.chat_id == Chats.id)
        .where(ChatMembers.account_id == user_id)
        .where(Chats.closed_at.is_(None))
    )
    if chat_ids is not None:
        query = query.where(Chats.id.in_(chat_ids))
    mine: dict[uuid.UUID, tuple[Chats, ChatMembers]] = {}
    for chat, member in (await db.execute(query)).tuples().all():
        if chat.id not in mine or member.role == "player":
            mine[chat.id] = (chat, member)
    if not mine:
        return []

    last = dict(
        (
            await db.execute(
                select(ChatMessages.chat_id, func.max(ChatMessages.id))
                .where(ChatMessages.chat_id.in_(mine))
                .group_by(ChatMessages.chat_id)
            )
        )
        .tuples()
        .all()
    )
    last_at = (
        dict(
            (
                await db.execute(
                    select(ChatMessages.chat_id, ChatMessages.created_at).where(
                        ChatMessages.id.in_(list(last.values()))
                    )
                )
            )
            .tuples()
            .all()
        )
        if last
        else {}
    )
    titles = await _match_titles(list(mine), db)

    out: list[ChatView] = []
    for chat_id, (chat, member) in mine.items():
        title = titles.get(chat_id)
        out.append(
            {
                "id": str(chat_id),
                "kind": chat.kind,
                "role": member.role,
                "title": title["title"] if title else "Chat",
                "subtitle": title["subtitle"] if title else None,
                "eventPublicId": title["eventPublicId"] if title else None,
                "matchCode": title["matchCode"] if title else None,
                "hasUnread": (last.get(chat_id) or 0) > (member.last_read_message_id or 0),
                "lastMessageAt": _iso(last_at.get(chat_id)),
                "closesAt": _iso(chat.closes_at),
                "openedAt": chat.opened_at.isoformat(),
            }
        )
    out.sort(key=lambda c: c["lastMessageAt"] or c["openedAt"], reverse=True)
    return out


async def _match_titles(chat_ids: list[uuid.UUID], db: AsyncSession) -> dict[uuid.UUID, MatchTitle]:
    """
    { chat id: title parts } for the match chats among them: "Alpha vs Bravo", "Winter Cup · r1m2".
    """

    rows = (
        (
            await db.execute(
                select(MatchChats.chat_id, BracketMatches, BracketEvents)
                .join(BracketMatches, BracketMatches.id == MatchChats.match_id)
                .join(BracketEvents, BracketEvents.id == MatchChats.event_id)
                .where(MatchChats.chat_id.in_(chat_ids))
            )
        )
        .tuples()
        .all()
    )
    entry_ids = {x for _, m, _ in rows for x in (m.entry_a_id, m.entry_b_id) if x}
    names = (
        dict(
            (
                await db.execute(
                    select(BracketEntries.id, BracketEntries.name).where(
                        BracketEntries.id.in_(entry_ids)
                    )
                )
            )
            .tuples()
            .all()
        )
        if entry_ids
        else {}
    )

    def name(entry_id: uuid.UUID | None) -> str:
        return names.get(entry_id, "TBD") if entry_id else "TBD"

    return {
        chat_id: {
            "title": f"{name(m.entry_a_id)} vs {name(m.entry_b_id)}",
            "subtitle": f"{facts_of(e).name} · {m.code.upper()}",
            "eventPublicId": e.public_id,
            "matchCode": m.code,
        }
        for chat_id, m, e in rows
    }
