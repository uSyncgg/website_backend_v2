from tests.support.outside_request import OutsideRequest, OutsideResponse


class FakeRealtime:
    """Accepts the chat messages the app broadcasts through Supabase."""

    def respond(self, request: OutsideRequest) -> OutsideResponse | None:
        if (request.method, request.path) != ("POST", "/realtime/v1/api/broadcast"):
            return None
        return OutsideResponse(202, {})
