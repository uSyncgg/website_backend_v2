from dataclasses import dataclass

from supabase import AsyncClient

from app.services import event_images, proof_pictures
from app.services.event_images import EventFile
from app.services.proof_pictures import ProofPicture


@dataclass(frozen=True)
class EventFiles:
    """
    The stored files that deleted events leave behind.

    ::param images their own Banner and Header Images
    ::param proofs the proof pictures of their Event Claims
    """

    images: list[EventFile]
    proofs: list[ProofPicture]


async def delete_event_files(files: EventFiles, supabase: AsyncClient) -> None:
    """Call it once the delete is committed. A failure is logged, not raised."""

    await event_images.delete_files(files.images, supabase)
    await proof_pictures.delete_pictures(files.proofs, supabase)
