from typing import Annotated

from fastapi import Body
from pydantic import PlainValidator

from app.models.host_data import PrizeBasis
from app.schemas.brackets import CamelModel
from app.schemas.event_drafts import HostedSetupFields, PublishedEventOut
from app.schemas.form_reading import ReadForm, RefusesUnknownKeys, read_form


class ConversionForm(HostedSetupFields, RefusesUnknownKeys):
    """
    What a host fills in to convert a listed event to hosted. Unset fields are missing, as when
    publishing. A key it doesn't know is refused, so a client can't think it changed something the
    event keeps, such as its name.
    """

    known_fields = HostedSetupFields


def _read_conversion_form(sent: dict[str, object]) -> ReadForm[ConversionForm]:
    return read_form(ConversionForm, sent)


# So a value outside its limits is reported with the form's other problems, and only once the
# event is known to convert. The API description still shows the form and its limits.
SentConversionForm = Annotated[
    ReadForm[ConversionForm],
    PlainValidator(_read_conversion_form, json_schema_input_type=ConversionForm),
    Body(),
]


class ConversionStartOut(CamelModel):
    """
    What the listing already says, named as in ConversionForm. Null where it doesn't say. A listed
    event's facts can be outside a hosted event's limits, which converting checks.
    """

    host_profile: str | None
    entry_fee_cents: int | None
    team_size: str | None
    game_title: str | None
    game_mode: str | None
    best_of: int | None
    platform: str | None
    # The advertised prize, for reference. The form has its own prize settings.
    prize_cents: int | None
    prize_basis: PrizeBasis | None


class ConvertedEventOut(PublishedEventOut):
    bracket_public_id: str
