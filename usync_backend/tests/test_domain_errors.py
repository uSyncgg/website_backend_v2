from collections.abc import Iterator

import httpx
import pytest

from app.core.errors import Conflict, DomainError, Invalid, NotAllowed, NotFound
from main import app

PATH = "/raise-domain-error"


@pytest.fixture
def raised_error(request: pytest.FixtureRequest) -> Iterator[None]:
    """A temporary route on the real app that raises the parametrized error."""

    error: DomainError = request.param

    async def raise_error() -> None:
        raise error

    routes = list(app.router.routes)
    app.add_api_route(PATH, raise_error)
    yield
    app.router.routes[:] = routes


@pytest.mark.parametrize(
    ("raised_error", "status_code", "message"),
    [
        pytest.param(NotFound("Event not found."), 404, "Event not found.", id="not found"),
        pytest.param(
            NotAllowed("Only an Event Admin can edit this."),
            403,
            "Only an Event Admin can edit this.",
            id="not allowed",
        ),
        pytest.param(
            Conflict("This Pass Tier is full."), 409, "This Pass Tier is full.", id="conflict"
        ),
        pytest.param(
            Invalid("The end must be after the start."),
            422,
            "The end must be after the start.",
            id="invalid",
        ),
    ],
    indirect=["raised_error"],
)
async def test_domain_error_reaches_the_client_as_its_status_and_detail(
    client: httpx.AsyncClient, raised_error: None, status_code: int, message: str
):
    response = await client.get(PATH)

    assert response.status_code == status_code
    assert response.json() == {"detail": message}
