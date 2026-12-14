from fastapi.routing import APIRoute

from main import app


def _api_routes() -> list[APIRoute]:
    return [route for route in app.routes if isinstance(route, APIRoute)]


def test_pass_orders_serve_the_four_pass_order_operations() -> None:
    operations = {
        (method, route.path)
        for route in _api_routes()
        if route.path.startswith("/pass-orders/")
        for method in route.methods
    }

    assert operations == {
        ("GET", "/pass-orders/event/{path}/passes"),
        ("POST", "/pass-orders/event-form-submission"),
        ("POST", "/pass-orders/{pass_order_id}/payment-intent"),
        ("GET", "/pass-orders/{pass_order_id}/receipt"),
    }


def test_old_event_registration_api_is_gone() -> None:
    old = [route.path for route in _api_routes() if route.path.startswith("/event-registration")]

    assert old == []


def test_pass_orders_name_the_pass_order_id() -> None:
    submission = next(
        route for route in _api_routes() if route.path == "/pass-orders/event-form-submission"
    )

    assert "pass_order_id" in submission.response_model.model_fields
    assert all(
        "registration_id" not in route.path
        for route in _api_routes()
        if route.path.startswith("/pass-orders")
    )
