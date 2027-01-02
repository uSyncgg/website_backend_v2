import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Literal, NewType, TypedDict
from urllib.parse import quote, unquote

from fastapi import UploadFile
from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession
from supabase import AsyncClient

from app.core.dependencies import AfterCommit
from app.core.settings import required_setting
from app.models.host_data import Events, LeagueParentEvents, ListedEvent
from app.schemas.event_images import OwnImagesOut
from app.services.images import moderate_image, read_image_upload, remove_images, store_image

# Banner and Header Images (GLOSSARY.md), on Draft Events, published ones and League Parents. Each
# one's uploads are in a folder named by its id, which a Draft Event keeps when it's published.
# Listings uSync wrote can link to files elsewhere in the bucket, which they share, so those are
# never deleted.

EventImage = Literal["banner", "header"]
# The path of a file in its event's own folder. Only own_files makes one, so nothing else can be
# deleted.
EventFile = NewType("EventFile", str)

_BUCKET = "event_images"
_BANNER_SIZE = 512
_HEADER_MAX_WIDTH = 1920
# What the database has for an event that never had an image.
_NONE = "pending"

_DEFAULT_BANNER = "defaults/banner.webp"
# uSync's shared headers, which stand in until there's one generic header for every event.
_SHARED_HEADERS = "General Headers/"
_DEFAULT_LAN_HEADER = f"{_SHARED_HEADERS}moredetailersheader2 9.1.26.webp"
_DEFAULT_HEADER = f"{_SHARED_HEADERS}moredetailersheader 9.1.26.webp"


@dataclass(frozen=True)
class ChangedImages:
    """
    A change to an event's or draft's images that isn't committed yet.

    ::param images what it has of its own now
    ::param unused the files it no longer uses
    ::param is_published whether it's on public pages, so in the listing caches too
    """

    images: OwnImagesOut
    unused: list[EventFile]
    is_published: bool


class ShownParentImages(TypedDict):
    banner_img: str
    header_img: str


class ShownImages(ShownParentImages):
    header_img_is_default: bool


def shown_images(event: Events) -> ShownImages:
    """The images an event's pages and listings show: its own, or else uSync's defaults."""

    own = own_images(event)
    banner = own.get("banner")
    header = own.get("header") if event.is_verified else None
    default_header = _DEFAULT_LAN_HEADER if event.event_type == "lan" else _DEFAULT_HEADER
    return {
        "banner_img": banner or _public_url(_DEFAULT_BANNER),
        "header_img": header or _public_url(default_header),
        "header_img_is_default": header is None,
    }


def shown_parent_images(parent: LeagueParentEvents) -> ShownParentImages:
    """
    shown_images for a League Parent. Its own header shows even if it isn't verified, as only uSync
    staff can give it one.
    """

    own = own_images(parent)
    return {
        "banner_img": own.get("banner") or _public_url(_DEFAULT_BANNER),
        "header_img": own.get("header") or _public_url(_DEFAULT_HEADER),
    }


def loses_header_unverified(event: Events) -> bool:
    """Whether the event shows a header of its own, which it only does while it's verified."""

    return event.is_verified and "header" in own_images(event)


def own_images(event: Events | ListedEvent) -> dict[EventImage, str]:
    """
    The images the event has instead of uSync's defaults, uploaded or linked by uSync. A header is
    included even if the event isn't verified, so doesn't show it.
    """

    images: dict[EventImage, str] = {}
    if event.banner_img not in ("", _NONE):
        images["banner"] = event.banner_img
    if not _is_default_header(event.header_img):
        images["header"] = event.header_img
    return images


async def replace_image(
    image: EventImage,
    file: UploadFile,
    event_id: uuid.UUID,
    save: Callable[[str], Awaitable[ChangedImages]],
    db: AsyncSession,
    openai: AsyncOpenAI,
    after_commit: AfterCommit,
) -> OwnImagesOut:
    """
    Checks, moderates and stores an uploaded image, saves its URL and commits, then deletes the
    files it replaced. If it can't be saved, the new file is deleted instead. Check who's asking
    before calling this: it ends the caller's transaction, so none is open while other services
    answer.

    ::param save puts the image's URL on the event, or raises if the event can't have it any more.
    It doesn't commit.

    ::return the images the event has of its own now
    """

    await db.rollback()
    if image == "banner":
        content = await read_image_upload(file, square=_BANNER_SIZE)
    else:
        content = await read_image_upload(file, max_width=_HEADER_MAX_WIDTH)
    await moderate_image(
        content, openai, refusal="This image is not allowed. Please upload another."
    )
    path = await store_image(
        content,
        _BUCKET,
        str(event_id),
        after_commit.supabase,
        failure="Could not save the image. Try again.",
    )
    try:
        changed = await save(_public_url(path))
        await db.commit()
    except Exception:
        await db.rollback()
        await delete_files([EventFile(path)], after_commit.supabase)
        raise
    await _follow_up(changed, after_commit)
    return changed.images


async def commit_change(
    changed: ChangedImages, db: AsyncSession, after_commit: AfterCommit
) -> OwnImagesOut:
    """Commits, then deletes the files that aren't used any more. replace_image does this itself."""

    await db.commit()
    await _follow_up(changed, after_commit)
    return changed.images


async def _follow_up(changed: ChangedImages, after_commit: AfterCommit) -> None:
    if changed.is_published:
        after_commit.listing_caches.clear()
    await delete_files(changed.unused, after_commit.supabase)


def set_images(
    event: Events | LeagueParentEvents, images: Mapping[EventImage, str | None]
) -> ChangedImages:
    """
    Changes a published event's or League Parent's images, None being no image, and leaves the rest. The caller has
    locked the event, and commits.
    """

    replaced: list[str] = []
    for image, url in images.items():
        if image == "banner":
            replaced.append(event.banner_img)
            event.banner_img = url or _NONE
        else:
            replaced.append(event.header_img)
            event.header_img = url or _NONE
    return ChangedImages(
        images_out(own_images(event)), own_files(event.id, replaced), is_published=True
    )


def images_out(images: Mapping[EventImage, str]) -> OwnImagesOut:
    return OwnImagesOut(banner_img=images.get("banner"), header_img=images.get("header"))


def uploaded_images(
    event_id: uuid.UUID, urls: Mapping[EventImage, object]
) -> dict[EventImage, str]:
    """The ones that are files uploaded for the event, leaving out any other link or value."""

    return {
        image: url
        for image, url in urls.items()
        if isinstance(url, str) and own_files(event_id, [url])
    }


def own_files(event_id: uuid.UUID, urls: Iterable[str]) -> list[EventFile]:
    """Which of these image URLs are files in the event's own folder."""

    folder = _public_url(f"{event_id}/")
    return [
        EventFile(f"{event_id}/{unquote(url.removeprefix(folder))}")
        for url in urls
        if url.startswith(folder)
    ]


async def delete_files(files: Iterable[EventFile], supabase: AsyncClient) -> None:
    """
    Call it once the change that stopped using them is committed. A failure is logged, not raised.
    """

    await remove_images(_BUCKET, list(files), supabase)


def _is_default_header(url: str) -> bool:
    return url in ("", _NONE) or f"/{_BUCKET}/{_SHARED_HEADERS}" in unquote(url)


def _public_url(path: str) -> str:
    storage = f"{required_setting('SUPABASE_URL').rstrip('/')}/storage/v1/object/public"
    return f"{storage}/{_BUCKET}/{quote(path)}"
