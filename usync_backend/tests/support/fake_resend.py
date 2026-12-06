import json
from typing import Any

from tests.support.outside_request import OutsideRequest, OutsideResponse


class FakeResend:
    """
    Accepts every email and keeps it in `emails`, as sent: from, to, subject, html. Set `down` to
    refuse them all instead; those go in `refused_emails`.
    """

    def __init__(self) -> None:
        self.emails: list[dict[str, Any]] = []
        self.refused_emails: list[dict[str, Any]] = []
        self.down = False

    def respond(self, request: OutsideRequest) -> OutsideResponse | None:
        if (request.method, request.path) != ("POST", "/emails"):
            return None
        if self.down:
            self.refused_emails.append(json.loads(request.body))
            return OutsideResponse(
                500, {"statusCode": 500, "name": "application_error", "message": "Resend is down"}
            )
        self.emails.append(json.loads(request.body))
        return OutsideResponse(200, {"id": f"email_{len(self.emails)}"})
