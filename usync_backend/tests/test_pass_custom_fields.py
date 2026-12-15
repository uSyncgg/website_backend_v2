from typing import Any

import httpx
import pytest

from app.models.pass_orders import PassField
from tests.support.passes import SlotsTaken, create_pass, order_pass, slots_taken

SHIRT: PassField = {"key": "shirt_size", "label": "Shirt size", "type": "text", "required": True}
RULES: PassField = {"key": "rules", "label": "I agree", "type": "checkbox", "required": True}
EMAIL: PassField = {"key": "parent_email", "label": "Parent's email", "type": "email"}

BLANK_ANSWERS = [
    pytest.param({}, id="missing"),
    pytest.param({"question": None}, id="null"),
    pytest.param({"question": ""}, id="empty"),
    pytest.param({"question": "   "}, id="spaces"),
    pytest.param({"question": False}, id="unticked"),
]


@pytest.mark.parametrize("shirt_size", ["Large", "my shirt_size is M", "0"])
async def test_order_answering_every_required_custom_field_is_accepted(
    client: httpx.AsyncClient, shirt_size: Any
):
    lan_pass = await create_pass(custom_fields=[SHIRT, RULES])
    answers = {"shirt_size": shirt_size, "rules": True}

    order = await order_pass(client, lan_pass, answers=answers)

    assert order.status_code == 200
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=None)
    receipt = await client.get(f"/pass-orders/{order.json()['pass_order_id']}/receipt")
    assert receipt.json()["custom_fields"] == answers


@pytest.mark.parametrize("answer", [0, 1, 7.5, ["Large"], {"size": "Large"}])
async def test_custom_answer_that_is_not_text_or_a_bool_is_refused_and_takes_no_slot(
    client: httpx.AsyncClient, answer: Any
):
    lan_pass = await create_pass(shared_capacity=10, custom_fields=[SHIRT])

    order = await order_pass(client, lan_pass, answers={"shirt_size": answer})

    assert order.status_code == 422
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=0, shared=0)


async def test_null_answer_to_an_optional_question_is_left_off_the_receipt(
    client: httpx.AsyncClient,
):
    notes: PassField = {"key": "notes", "label": "Notes", "type": "text"}
    lan_pass = await create_pass(custom_fields=[SHIRT, notes])

    order = await order_pass(client, lan_pass, answers={"shirt_size": "Large", "notes": None})

    assert order.status_code == 200
    receipt = await client.get(f"/pass-orders/{order.json()['pass_order_id']}/receipt")
    assert receipt.json()["custom_fields"] == {"shirt_size": "Large"}


@pytest.mark.parametrize("answers", BLANK_ANSWERS)
@pytest.mark.parametrize("type_", ["text", "checkbox", "email"])
async def test_blank_required_custom_field_is_refused_and_takes_no_slot(
    client: httpx.AsyncClient, type_: str, answers: dict[str, Any]
):
    field: PassField = {"key": "question", "type": type_, "required": True}
    lan_pass = await create_pass(shared_capacity=10, custom_fields=[field])

    order = await order_pass(client, lan_pass, answers=answers)

    assert order.status_code == 400
    assert order.json()["detail"] == "Missing required field: question"
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=0, shared=0)


@pytest.mark.parametrize("answers", BLANK_ANSWERS)
@pytest.mark.parametrize("type_", ["text", "checkbox", "email"])
async def test_optional_custom_field_can_be_left_blank(
    client: httpx.AsyncClient, type_: str, answers: dict[str, Any]
):
    field: PassField = {"key": "question", "type": type_, "required": False}
    lan_pass = await create_pass(custom_fields=[field])

    order = await order_pass(client, lan_pass, answers=answers)

    assert order.status_code == 200
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=None)


@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize("answer", ["not an email", True])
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
@pytest.mark.parametrize("answer", [0, 7, ["a@example.com"], {"@": "@"}])
async def test_email_answer_that_is_not_text_or_a_bool_is_refused_and_takes_no_slot(
    client: httpx.AsyncClient, required: bool, answer: Any
):
    field: PassField = {**EMAIL, "required": required}
    lan_pass = await create_pass(shared_capacity=10, custom_fields=[field])

    order = await order_pass(client, lan_pass, answers={"parent_email": answer})

    assert order.status_code == 422
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=0, shared=0)


@pytest.mark.parametrize("required", [True, False])
async def test_custom_field_with_an_email_is_accepted(client: httpx.AsyncClient, required: bool):
    field: PassField = {**EMAIL, "required": required}
    lan_pass = await create_pass(custom_fields=[field])

    order = await order_pass(client, lan_pass, answers={"parent_email": "parent@example.com"})

    assert order.status_code == 200
    assert await slots_taken(client, lan_pass) == SlotsTaken(tier=1, shared=None)
