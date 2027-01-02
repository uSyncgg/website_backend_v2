import base64
import io
import logging
import uuid

from fastapi import HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from openai import AsyncOpenAI
from openai.types import ModerationImageURLInputParam
from PIL import Image, ImageOps, UnidentifiedImageError
from storage3.utils import StorageException
from supabase import AsyncClient

from app.core.errors import Invalid

logger = logging.getLogger(__name__)

# Shared by every image upload (profile pictures, event claim proofs, event images). The frontend
# mirrors these in utils/imageUpload.js.
MAX_IMAGE_SIZE = 5 * 1024 * 1024
ACCEPTED_IMAGE_TYPES = {"JPEG", "WEBP", "PNG"}
MAX_PIXELS = 25_000_000


def sanitize_image(
    raw: bytes,
    *,
    square: int | None = None,
    max_side: int | None = None,
    max_width: int | None = None,
) -> bytes:
    """
    Checks the bytes really are an accepted image and re-encodes them as WebP, which drops any
    metadata (EXIF location etc.). Raises ValueError / Pillow errors on anything invalid.

    ::param square crop to a centred square of this size
    ::param max_side otherwise, shrink so the longest side is at most this, keeping the shape
    ::param max_width otherwise, shrink to at most this wide, keeping the shape
    """

    with Image.open(io.BytesIO(raw)) as img:
        if img.format not in ACCEPTED_IMAGE_TYPES:
            raise ValueError("unsupported format")

        if img.width * img.height > MAX_PIXELS:
            raise ValueError("image is too large")

        image = ImageOps.exif_transpose(img).convert("RGBA")

        if square:
            image = ImageOps.fit(image, (square, square), Image.Resampling.LANCZOS)
        elif max_side:
            image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        elif max_width:
            image.thumbnail((max_width, image.height), Image.Resampling.LANCZOS)

        out = io.BytesIO()
        image.save(out, "WEBP", quality=85)

        return out.getvalue()


async def read_image_upload(
    file: UploadFile,
    *,
    square: int | None = None,
    max_side: int | None = None,
    max_width: int | None = None,
) -> bytes:
    """
    Reads an upload (refusing anything over MAX_IMAGE_SIZE without reading the rest) and
    sanitizes it off the event loop. 413 if too big, 422 if it isn't a valid image.
    """

    raw = await file.read(MAX_IMAGE_SIZE + 1)

    if len(raw) > MAX_IMAGE_SIZE:
        raise HTTPException(status_code=413, detail="Image size is too large")

    try:
        return await run_in_threadpool(
            sanitize_image, raw, square=square, max_side=max_side, max_width=max_width
        )
    except (ValueError, UnidentifiedImageError, Image.DecompressionBombError, OSError):
        raise HTTPException(422, "Invalid image")


async def moderate_image(image: bytes, openai: AsyncOpenAI, *, refusal: str) -> None:
    """
    Refuses the image when OpenAI's moderation flags it.

    ::param image from read_image_upload
    ::param refusal what the user is told
    """

    b64 = base64.b64encode(image).decode("ascii")
    sent: ModerationImageURLInputParam = {
        "type": "image_url",
        "image_url": {"url": f"data:image/webp;base64,{b64}"},
    }

    response = await openai.moderations.create(model="omni-moderation-latest", input=[sent])

    if response.results[0].flagged:
        raise Invalid(refusal)


async def store_image(
    image: bytes, bucket: str, folder: str, supabase: AsyncClient, *, failure: str
) -> str:
    """
    Uploads an image to a new file in the folder, and returns its path in the bucket. 502 if it
    can't be stored.

    ::param image from read_image_upload
    ::param failure what the user is told if it can't be stored
    """

    path = f"{folder}/{uuid.uuid4()!s}.webp"

    try:
        await supabase.storage.from_(bucket).upload(
            path, image, {"content-type": "image/webp", "upsert": "false"}
        )
    except StorageException:
        logger.exception("Upload to %s failed.", bucket)
        raise HTTPException(502, failure)

    return path


async def remove_images(bucket: str, paths: list[str], supabase: AsyncClient) -> bool:
    """
    Best effort: a failure is logged, as whatever used the files has already changed.

    ::return whether none of the files is left
    """

    if not paths:
        return True

    try:
        await supabase.storage.from_(bucket).remove(paths)
    except Exception:
        logger.exception("Failed to remove %s from %s", paths, bucket)
        return False
    return True


async def remove_folder(bucket: str, folder: str, supabase: AsyncClient) -> None:
    """Every file in a folder of the bucket. Best effort, as remove_images."""

    try:
        files = await supabase.storage.from_(bucket).list(folder)
    except Exception:
        logger.exception("Failed to list %s in %s", folder, bucket)
        return
    await remove_images(bucket, [f"{folder}/{file['name']}" for file in files], supabase)
