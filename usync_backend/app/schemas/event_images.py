from app.schemas.brackets import CamelModel


class EventImagesOut(CamelModel):
    """
    A published event's own images, each null while uSync's default stands in. The header is here
    even if the event isn't verified, so its page still shows the default one.
    """

    banner_img: str | None
    header_img: str | None
