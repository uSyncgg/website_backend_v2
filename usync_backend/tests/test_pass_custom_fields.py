from typing import Any

import httpx
import pytest

from app.models.event_registration import PassField
from tests.support.passes import SlotsTaken, create_pass, order_pass, slots_taken

SHIRT: PassField = {"key": "shirt_size", "label": "Shirt size", "type": "text", "required": True}
RULES: PassField = {"key": "rules", "label": "I agree", "type": "checkbox", "required": True}
EMAIL: PassField = {"key": "parent_email", "label": "Parent's email", "type": "email"}

BLANK_ANSWERS = [
    pytest.param({}, id="missing"),
    pytest.param(None, id="null"),
    pytest.param("", id="empty"),
    pytest.param("   ", id="spaces"),
    pytest.param(False, id="unticked"),
]


def answering(field: PassField, answer: Any) -> dict[str, Any]:
    return {} if answer == {} else {field["key"]: answer}


@pytest.mark.parametrize("shirt_size", ["Large", "my shirt_size is M", "0", 0])
async def test_order_answering_every_required_custom_field_is_accepted(
    client: httpx.AsyncClient, shirt_size: Any
):
    lan_pass = await create_pass(custom_fields=[SHIRT, RULES])
    answers = {"shirt_size": shirt_size, "rules": True}

    order = await order_pass(client, lan_pass, answers=answers)

    assert order.status_code == 200
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=None)
    receipt = await client.get(f"/event-registration/{order.json()['registration_id']}/receipt")
    assert receipt.json()["custom_fields"] == answers


@pytest.mark.parametrize("answer", BLANK_ANSWERS)
@pytest.mark.parametrize("type_", ["text", "checkbox", "email"])
async def test_blank_required_custom_field_is_refused_and_takes_no_slot(
    client: httpx.AsyncClient, type_: str, answer: Any
):
    field: PassField = {"key": "question", "type": type_, "required": True}
    lan_pass = await create_pass(shared_capacity=10, custom_fields=[field])

    order = await order_pass(client, lan_pass, answers=answering(field, answer))

    assert order.status_code == 400
    assert order.json()["detail"] == "Missing required field: question"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=0, shared=0)


@pytest.mark.parametrize("answer", BLANK_ANSWERS)
@pytest.mark.parametrize("type_", ["text", "checkbox", "email"])
async def test_optional_custom_field_can_be_left_blank(
    client: httpx.AsyncClient, type_: str, answer: Any
):
    field: PassField = {"key": "question", "type": type_, "required": False}
    lan_pass = await create_pass(custom_fields=[field])

    order = await order_pass(client, lan_pass, answers=answering(field, answer))

    assert order.status_code == 200
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=None)


@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize("answer", ["not an email", True, 0, 7, ["a@example.com"], {"@": "@"}])
async def test_custom_field_that_is_not_an_email_is_refused_and_takes_no_slot(
    client: httpx.AsyncClient, required: bool, answer: Any
):
    field: PassField = {**EMAIL, "required": required}
    lan_pass = await create_pass(shared_capacity=10, custom_fields=[field])

    order = await order_pass(client, lan_pass, answers={"parent_email": answer})

    assert order.status_code == 400
    assert order.json()["detail"] == "Invalid email for field: parent_email"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=0, shared=0)


@pytest.mark.parametrize("required", [True, False])
async def test_custom_field_with_an_email_is_accepted(client: httpx.AsyncClient, required: bool):
    field: PassField = {**EMAIL, "required": required}
    lan_pass = await create_pass(custom_fields=[field])

    order = await order_pass(client, lan_pass, answers={"parent_email": "parent@example.com"})

    assert order.status_code == 200
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=None)
