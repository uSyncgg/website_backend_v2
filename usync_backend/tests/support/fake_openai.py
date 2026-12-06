from tests.support.outside_request import OutsideRequest, OutsideResponse


class FakeOpenAI:
    """
    Moderation that flags nothing.
    """

    def respond(self, request: OutsideRequest) -> OutsideResponse | None:
        if (request.method, request.path) != ("POST", "/v1/moderations"):
            return None
        result = {
            "flagged": False,
            "categories": {},
            "category_scores": {},
            "category_applied_input_types": {},
        }
        return OutsideResponse(
            200, {"id": "modr_test", "model": "omni-moderation-latest", "results": [result]}
        )
