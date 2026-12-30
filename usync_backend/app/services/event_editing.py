from collections.abc import Collection

from fastapi import UploadFile
from openai import AsyncOpenAI
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import AfterCommit
from app.models.admin import MoneyRecord
from app.models.host_data import LanEvents
from app.schemas.addresses import AddressPickIn
from app.schemas.event_images import OwnImagesOut
from app.services import event_images, lan_address, staff_changes
from app.services import event_permissions as permissions
from app.services.address_lookup import HOSTS_COUNTRIES, STAFF_COUNTRIES, Country
from app.services.event_images import ChangedImages, EventImage
from app.services.lan_address import LanAddress
from app.services.published_address import EventAddressView, address_view

# Changing a published event's images and address, listed or hosted. A listed event's other details
# are in listed_editing, and a hosted one's change with its bracket's settings (brackets.update_event).


async def upload_image(
    user_id: str,
    event_id: str,
    image: EventImage,
    file: UploadFile,
    db: AsyncSession,
    openai: AsyncOpenAI,
    after_commit: AfterCommit,
) -> OwnImagesOut:
    """::param event_id the event's own id, or its bracket's public id"""

    acting = await permissions.whole_event_for_action(
        user_id, event_id, permissions.editing_details, db, lock=False
    )
    own_id = acting.target.event.id

    async def save(url: str) -> ChangedImages:
        # Again, as the event can be cancelled, converted or change hands during the upload.
        return await set_image(user_id, str(own_id), image, url, db)

    return await event_images.replace_image(image, file, own_id, save, db, openai, after_commit)


async def remove_image(
    user_id: str, event_id: str, image: EventImage, db: AsyncSession, after_commit: AfterCommit
) -> OwnImagesOut:
    """::param event_id as upload_image"""

    removed = await set_image(user_id, event_id, image, None, db)
    return await event_images.commit_change(removed, db, after_commit)


async def set_image(
    user_id: str, event_id: str, image: EventImage, url: str | None, db: AsyncSession
) -> ChangedImages:
    """
    Locks the event and changes one of its images, if the account may now. The caller commits
    (event_images.commit_change).

    ::param event_id as upload_image
    ::param url None to remove the image
    """

    acting = await permissions.whole_event_for_action(
        user_id, event_id, permissions.editing_details, db
    )
    event = acting.target.event
    before = event_images.own_images(event).get(image)
    changed = event_images.set_images(event, {image: url})
    await staff_changes.record_edit(acting, {image: before}, {image: url}, db)
    return changed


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
    lan_address.require_in_person(event)
    # So no transaction stays open during the lookup.
    await db.commit()
    match = await lan_address.pick(picked.reference, countries_for(acting))
    # Again, as the event can be cancelled or change hands meanwhile.
    locked = await permissions.whole_event_for_action(
        user_id, str(event.id), permissions.editing_details, db
    )
    before = address_view(await db.get(LanEvents, event.id))
    lan = await lan_address.change_address(
        locked.target.event, LanAddress(picked.address, match), db
    )
    changed = address_view(lan)
    await staff_changes.record_edit(locked, _address_record(before), _address_record(changed), db)
    await db.commit()
    after_commit.listing_caches.clear()
    return changed


def countries_for(acting: permissions.ActingOnWhole) -> Collection[Country]:
    """Where the event's new address can be. Hosted events are only in the United States."""

    is_listed = acting.target.event.hosting == "listed"
    return STAFF_COUNTRIES if is_listed and acting.only_as_staff else HOSTS_COUNTRIES


def _address_record(address: EventAddressView) -> MoneyRecord:
    return {"address": address["address"], "matched_address": address["matchedAddress"]}
