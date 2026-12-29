from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints


class AddressSearchIn(BaseModel):
    address: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]


class AddressMatchOut(BaseModel):
    """`reference` is what to send back when the host picks this match. It has no other meaning."""

    model_config = ConfigDict(from_attributes=True)

    reference: str
    address: str
    city: str
    state: str


class AddressMatchesOut(BaseModel):
    matches: list[AddressMatchOut]
