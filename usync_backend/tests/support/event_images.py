"""Changing a Draft Event's, published event's or League Parent's images, pictures to upload, and uSync's defaults."""

import io
from typing import Literal

import httpx
import pytest
from PIL import Image

from tests.support.accounts import Account
from tests.support.responses import json_object

type EventImage = Literal["banner", "header"]
IMAGES: tuple[EventImage, ...] = ("banner", "header")
both_images = pytest.mark.parametrize("image", IMAGES)

BUCKET_URL = "https://supabase.invalid/storage/v1/object/public/event_images"
# What an event shows without its own images. LANs have a header of their own.
DEFAULT_BANNER = f"{BUCKET_URL}/defaults/banner.webp"
LAN_HEADER = f"{BUCKET_URL}/General%20Headers/moredetailersheader2%209.1.26.webp"
OTHER_HEADER = f"{BUCKET_URL}/General%20Headers/moredetailersheader%209.1.26.webp"


def picture(
    width: int = 800, height: int = 600, *, color: str = "red", file_type: str = "PNG"
) -> bytes:
    """
    A plain image file.

    ::param file_type as Pillow names it
    """

    return saved(Image.new("RGB", (width, height), color), file_type)


def saved(image: Image.Image, file_type: str = "PNG", *, exif: Image.Exif | None = None) -> bytes:
    file = io.BytesIO()
    image.save(file, file_type, exif=exif or Image.Exif())
    return file.getvalue()


def opened(file: bytes) -> Image.Image:
    return Image.open(io.BytesIO(file))


not_accepted_images = pytest.mark.parametrize(
    ("file", "status_code", "detail"),
    [
        (b"0" * (5 * 1024 * 1024 + 1), 413, "Image size is too large"),
        (picture(file_type="GIF"), 422, "Invalid image"),
        (b"not an image", 422, "Invalid image"),
    ],
    ids=["too big", "GIF", "not an image"],
)


async def upload_image(
    client: httpx.AsyncClient,
    host: Account,
    draft_id: str,
    image: EventImage,
    file: bytes | None = None,
) -> httpx.Response:
    return await _upload(client, host, f"/event-drafts/{draft_id}", image, file)


async def uploaded(
    client: httpx.AsyncClient,
    host: Account,
    draft_id: str,
    image: EventImage,
    file: bytes | None = None,
) -> str:
    """upload_image, for a file that's accepted. The image's URL."""

    return _url_of(image, await upload_image(client, host, draft_id, image, file))


async def remove_image(
    client: httpx.AsyncClient, host: Account, draft_id: str, image: EventImage
) -> httpx.Response:
    return await _remove(client, host, f"/event-drafts/{draft_id}", image)


async def upload_event_image(
    client: httpx.AsyncClient,
    account: Account,
    event_id: object,
    image: EventImage,
    file: bytes | None = None,
) -> httpx.Response:
    """::param event_id the published event's own id, or its bracket's public id"""

    return await _upload(client, account, f"/events/{event_id}", image, file)


async def uploaded_to_event(
    client: httpx.AsyncClient,
    account: Account,
    event_id: object,
    image: EventImage,
    file: bytes | None = None,
) -> str:
    """upload_event_image, for a file that's accepted. The image's URL."""

    return _url_of(image, await upload_event_image(client, account, event_id, image, file))


async def remove_event_image(
    client: httpx.AsyncClient, account: Account, event_id: object, image: EventImage
) -> httpx.Response:
    """::param event_id as upload_event_image"""

    return await _remove(client, account, f"/events/{event_id}", image)


async def upload_parent_image(
    client: httpx.AsyncClient,
    staff: Account,
    parent_id: object,
    image: EventImage,
    file: bytes | None = None,
) -> httpx.Response:
    """::param parent_id a League Parent's id"""

    return await _upload(client, staff, f"/admin/league-parents/{parent_id}", image, file)


async def uploaded_to_parent(
    client: httpx.AsyncClient,
    staff: Account,
    parent_id: object,
    image: EventImage,
    file: bytes | None = None,
) -> str:
    """upload_parent_image, for a file that's accepted. The image's URL."""

    return _url_of(image, await upload_parent_image(client, staff, parent_id, image, file))


async def remove_parent_image(
    client: httpx.AsyncClient, staff: Account, parent_id: object, image: EventImage
) -> httpx.Response:
    return await _remove(client, staff, f"/admin/league-parents/{parent_id}", image)


def _url_of(image: EventImage, upload: httpx.Response) -> str:
    url: str = json_object(upload)[f"{image}Img"]
    return url


async def _upload(
    client: httpx.AsyncClient, account: Account, url: str, image: EventImage, file: bytes | None
) -> httpx.Response:
    return await client.put(
        f"{url}/images/{image}",
        files={"file": ("artwork", picture() if file is None else file)},
        headers=account.headers,
    )


async def _remove(
    client: httpx.AsyncClient, account: Account, url: str, image: EventImage
) -> httpx.Response:
    return await client.delete(f"{url}/images/{image}", headers=account.headers)
