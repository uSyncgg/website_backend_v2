import json
from typing import Any

from fastapi.routing import APIRoute
from pydantic import TypeAdapter

from main import app

NEW_PREFIX, OLD_PREFIX = "/pass-orders", "/event-registration"
NEW_ID, OLD_ID = "pass_order_id", "registration_id"


def _routes(prefix: str) -> dict[tuple[str, str], Any]:
    """(method, path without the prefix, in the new names) -> response model."""

    routes: dict[tuple[str, str], Any] = {}
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path.startswith(f"{prefix}/"):
            path = route.path.removeprefix(prefix).replace(OLD_ID, NEW_ID)
            for method in route.methods:
                routes[(method, path)] = route.response_model
    return routes


def _shape(response_model: Any) -> str:
    """The JSON the model sends, with the old id field named like the new one."""

    schema = json.dumps(TypeAdapter(response_model).json_schema(), sort_keys=True)
    # Titles and descriptions come from the Python class, not what the frontend gets.
    schema = json.loads(schema.replace(OLD_ID, NEW_ID).replace(OLD_ID.title(), NEW_ID.title()))
    return json.dumps(_without_docs(schema), sort_keys=True)


def _without_docs(schema: Any) -> Any:
    if isinstance(schema, dict):
        return {
            key: _without_docs(value)
            for key, value in schema.items()
            if key not in ("title", "description")
        }
    if isinstance(schema, list):
        return [_without_docs(value) for value in schema]
    return schema


def test_every_pass_order_route_has_an_event_registration_twin_and_back() -> None:
    new, old = _routes(NEW_PREFIX), _routes(OLD_PREFIX)

    assert len(new) == 4
    assert new.keys() == old.keys()
    for operation, response_model in new.items():
        assert _shape(response_model) == _shape(old[operation]), operation


def test_pass_orders_name_the_pass_order_id() -> None:
    submission = next(
        route
        for route in app.routes
        if isinstance(route, APIRoute) and route.path == f"{NEW_PREFIX}/event-form-submission"
    )

    assert NEW_ID in submission.response_model.model_fields
    assert all(
        OLD_ID not in route.path
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith(NEW_PREFIX)
    )
