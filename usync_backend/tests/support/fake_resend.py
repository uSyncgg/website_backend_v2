import json
from typing import Any

from tests.support.outside_request import OutsideRequest, OutsideResponse


class FakeResend:
    """
    Accepts every email and keeps it in `emails`, as sent: from, to, subject, html.
    """

    def __init__(self) -> None:
        self.emails: list[dict[str, Any]] = []

    def respond(self, request: OutsideRequest) -> OutsideResponse | None:
        if (request.method, request.path) != ("POST", "/emails"):
            return None
        self.emails.append(json.loads(request.body))
        return OutsideResponse(200, {"id": f"email_{len(self.emails)}"})
