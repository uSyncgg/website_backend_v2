import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Literal, NewType, TypedDict
from urllib.parse import quote, unquote

from fastapi import UploadFile
from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession
from supabase import AsyncClient

from app.core.settings import required_setting
from app.models.host_data import Events
from app.services.images import moderate_image, read_image_upload, remove_images, store_image

# Banner and Header Images (GLOSSARY.md), on Draft Events and published ones. An event's uploads are
# in a folder named by its id, which a Draft Event keeps when it's published. Listings uSync wrote
# can link to files elsewhere in the bucket, which they share, so those are never deleted.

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


class ShownImages(TypedDict):
    banner_img: str
    header_img: str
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


def own_images(event: Events) -> dict[EventImage, str]:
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
    save: Callable[[str], Awaitable[list[EventFile]]],
    db: AsyncSession,
    supabase: AsyncClient,
    openai: AsyncOpenAI,
) -> None:
    """
    Checks, moderates and stores an uploaded image, saves its URL and commits, then deletes the
    files it replaced. If it can't be saved, the new file is deleted instead. Check who's asking
    before calling this: it ends the caller's transaction, so none is open while other services
    answer.

    ::param save puts the image's URL on the event, or raises if the event has gone meanwhile, and
    returns the files the event no longer uses. It doesn't commit.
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
        content, _BUCKET, str(event_id), supabase, failure="Could not save the image. Try again."
    )
    try:
        replaced = await save(_public_url(path))
        await db.commit()
    except Exception:
        await db.rollback()
        await delete_files([EventFile(path)], supabase)
        raise
    await delete_files(replaced, supabase)


def set_images(event: Events, images: Mapping[EventImage, str | None]) -> list[EventFile]:
    """
    Changes a published event's images, None being no image, and leaves the rest. The caller has
    locked the event, and commits.

    ::return the files the event no longer uses, for delete_files once that's committed
    """

    replaced: list[str] = []
    for image, url in images.items():
        if image == "banner":
            replaced.append(event.banner_img)
            event.banner_img = url or _NONE
        else:
            replaced.append(event.header_img)
            event.header_img = url or _NONE
    return own_files(event.id, replaced)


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
