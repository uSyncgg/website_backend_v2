"""Changing a Draft Event's or published event's images, pictures to upload, and uSync's defaults."""

import io
from typing import Literal

import httpx
from PIL import Image

from tests.support.accounts import Account

type EventImage = Literal["banner", "header"]

# What an event shows without its own images. LANs have a header of their own.
_BUCKET = "https://supabase.invalid/storage/v1/object/public/event_images"
DEFAULT_BANNER = f"{_BUCKET}/defaults/banner.webp"
LAN_HEADER = f"{_BUCKET}/General%20Headers/moredetailersheader2%209.1.26.webp"
OTHER_HEADER = f"{_BUCKET}/General%20Headers/moredetailersheader%209.1.26.webp"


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


async def upload_image(
    client: httpx.AsyncClient,
    host: Account,
    draft_id: str,
    image: EventImage,
    file: bytes | None = None,
) -> httpx.Response:
    return await _upload(client, host, f"/event-drafts/{draft_id}", image, file)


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


async def remove_event_image(
    client: httpx.AsyncClient, account: Account, event_id: object, image: EventImage
) -> httpx.Response:
    """::param event_id as upload_event_image"""

    return await _remove(client, account, f"/events/{event_id}", image)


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
