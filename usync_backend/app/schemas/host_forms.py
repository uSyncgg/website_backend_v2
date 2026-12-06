from typing import Any

from pydantic import BaseModel


class HostFormIn(BaseModel):
    """
    Validation class for payload information for the /hostform endpoint.
    """

    form_type: str
    payload: dict[str, Any]


class HostFormOut(BaseModel):
    """
    Validation class for the response payload information for the /hostform endpoint.
    """

    message: str
