from tests.support.outside_request import OutsideRequest, OutsideResponse


class FakeOpenAI:
    """
    Moderation that flags nothing, unless a test says to. It remembers how often it was asked.
    """

    def __init__(self) -> None:
        self.flags_everything = False
        self.moderation_calls = 0

    def respond(self, request: OutsideRequest) -> OutsideResponse | None:
        if (request.method, request.path) != ("POST", "/v1/moderations"):
            return None
        self.moderation_calls += 1
        result = {
            "flagged": self.flags_everything,
            "categories": {},
            "category_scores": {},
            "category_applied_input_types": {},
        }
        return OutsideResponse(
            200, {"id": "modr_test", "model": "omni-moderation-latest", "results": [result]}
        )
