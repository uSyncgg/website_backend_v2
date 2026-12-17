from tests.support.outside_request import OutsideRequest, OutsideResponse


class FakeSupabase:
    """Accepts the calls that delete an account's login and look for its files. It has none."""

    def respond(self, request: OutsideRequest) -> OutsideResponse | None:
        if request.method == "DELETE" and request.path.startswith("/auth/v1/admin/users/"):
            return OutsideResponse(200, {})
        if request.method == "POST" and request.path.startswith("/storage/v1/object/list/"):
            return OutsideResponse(200, [])
        return None
