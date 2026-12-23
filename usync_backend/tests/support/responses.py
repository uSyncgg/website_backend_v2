from typing import Any

import httpx

# Response JSON is outside data, so it's narrowed here, once, before tests read it.


def json_object(response: httpx.Response, status_code: int = 200) -> dict[str, Any]:
    """The response's JSON object, once the response has the status expected."""

    assert response.status_code == status_code, response.text
    return as_object(response.json())


def json_list(response: httpx.Response, status_code: int = 200) -> list[dict[str, Any]]:
    """The response's JSON list of objects, once the response has the status expected."""

    assert response.status_code == status_code, response.text
    body = response.json()
    assert isinstance(body, list), body
    return [as_object(item) for item in body]


def as_object(value: object) -> dict[str, Any]:
    """A JSON object read out of a response, such as one match from an event page."""

    assert isinstance(value, dict), value
    return value


def assert_refused(response: httpx.Response, status_code: int, detail: str) -> None:
    assert json_object(response, status_code)["detail"] == detail


def assert_refused_for(response: httpx.Response, problems: dict[str, str]) -> None:
    """A 422 with exactly these problems, one message for each field, in any order."""

    body = json_object(response, 422)
    errors = body["errors"]
    assert sorted((error["field"], error["message"]) for error in errors) == sorted(
        problems.items()
    )
    assert body["detail"] == " ".join(error["message"] for error in errors)


async def api_schemas(client: httpx.AsyncClient) -> dict[str, Any]:
    """The API description's schemas, by name."""

    return as_object((await api_description(client))["components"]["schemas"])


async def api_description(client: httpx.AsyncClient) -> dict[str, Any]:
    return json_object(await client.get("/openapi.json"))
