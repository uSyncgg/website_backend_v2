from app.schemas.brackets import CamelModel


class OwnImagesOut(CamelModel):
    """
    The images of a draft's or published event's own, each null while uSync's default stands in.
    The header is here even if the event isn't verified, so its page still shows the default one.
    """

    banner_img: str | None = None
    header_img: str | None = None
