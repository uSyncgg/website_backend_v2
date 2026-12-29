from fastapi import UploadFile
from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import AfterCommit
from app.core.errors import Conflict
from app.models.host_data import Events
from app.schemas.addresses import AddressPickIn
from app.schemas.event_images import EventImagesOut
from app.services import event_images, lan_address
from app.services import event_permissions as permissions
from app.services.event_images import EventFile, EventImage
from app.services.published_address import EventAddressView, address_view

# Changing a published event's details, listed or hosted. A hosted event's other details
# change with its bracket's settings (brackets.update_event).


async def upload_image(
    user_id: str,
    event_id: str,
    image: EventImage,
    file: UploadFile,
    db: AsyncSession,
    openai: AsyncOpenAI,
    after_commit: AfterCommit,
) -> EventImagesOut:
    """::param event_id the event's own id, or its bracket's public id"""

    acting = await permissions.whole_event_for_action(
        user_id, event_id, permissions.editing_details, db, lock=False
    )
    own_id = acting.target.event.id
    saved: list[EventImagesOut] = []

    async def save(url: str) -> list[EventFile]:
        # Again, as the event can be cancelled, converted or change hands during the upload.
        locked = await permissions.whole_event_for_action(
            user_id, str(own_id), permissions.editing_details, db
        )
        event = locked.target.event
        replaced = event_images.set_images(event, {image: url})
        saved.append(_images_out(event))
        return replaced

    await event_images.replace_image(image, file, own_id, save, db, after_commit.supabase, openai)
    after_commit.listing_caches.clear()
    return saved[0]


async def remove_image(
    user_id: str, event_id: str, image: EventImage, db: AsyncSession, after_commit: AfterCommit
) -> EventImagesOut:
    """::param event_id as upload_image"""

    acting = await permissions.whole_event_for_action(
        user_id, event_id, permissions.editing_details, db
    )
    event = acting.target.event
    removed = event_images.set_images(event, {image: None})
    images = _images_out(event)
    await db.commit()
    after_commit.listing_caches.clear()
    await event_images.delete_files(removed, after_commit.supabase)
    return images


async def change_address(
    user_id: str,
    event_id: str,
    picked: AddressPickIn,
    db: AsyncSession,
    after_commit: AfterCommit,
) -> EventAddressView:
    """
    Moves a published LAN to the match picked for its new address, looked up again by its
    reference.

    ::param event_id as upload_image
    """

    acting = await permissions.whole_event_for_action(
        user_id, event_id, permissions.editing_details, db, lock=False
    )
    event = acting.target.event
    if event.event_type != "lan":
        raise Conflict("Only a LAN or a convention has an address.")
    # So no transaction stays open during the lookup.
    await db.commit()
    match = await lan_address.pick(picked.reference)
    # Again, as the event can be cancelled or change hands meanwhile.
    locked = await permissions.whole_event_for_action(
        user_id, str(event.id), permissions.editing_details, db
    )
    lan = await lan_address.change_address(locked.target.event, picked.address, match, db)
    changed = address_view(lan)
    await db.commit()
    after_commit.listing_caches.clear()
    return changed


def _images_out(event: Events) -> EventImagesOut:
    images = event_images.own_images(event)
    return EventImagesOut(banner_img=images.get("banner"), header_img=images.get("header"))
