import httpx

from app.models.pass_orders import PassField, PassPlayer
from tests.support.passes import add_tier, create_lan, order_pass

# The API drops any field its response types leave out, without an error. So these check exactly
# what a pass tier's questions and a receipt's answers contain.

# Between them, every key a question can have.
QUESTIONS: list[PassField] = [
    {
        "key": "shirt_size",
        "label": "Shirt size",
        "type": "select",
        "required": True,
        "options": ["M", "L"],
    },
    {"key": "rules", "label": "I agree", "type": "checkbox", "required": True},
    {"key": "photos", "label": "Photos are fine", "type": "checkbox", "required": False},
    {"key": "notes"},
]
PLAYER_FIELDS: list[PassField] = [
    {
        "key": "gamertag",
        "label": "Activision ID",
        "type": "text",
        "required": True,
        "placeholder": "uSync",
    },
    {"key": "twitter", "label": "Twitter", "type": "text", "required": False},
]


async def test_a_pass_tier_has_its_questions_and_player_fields_as_stored(
    client: httpx.AsyncClient,
):
    lan = await create_lan()
    await add_tier(lan, tier_name="Team", custom_fields=QUESTIONS, player_fields=PLAYER_FIELDS)

    response = await client.get(f"/pass-orders/event/{lan.slug}/passes")

    assert response.status_code == 200, response.text
    [tier] = response.json()
    assert tier["form_fields"] == QUESTIONS
    assert tier["player_fields"] == PLAYER_FIELDS


async def test_a_receipt_has_text_and_checkbox_answers_exactly_as_given(
    client: httpx.AsyncClient,
):
    lan = await create_lan()
    lan_pass = await add_tier(lan, custom_fields=QUESTIONS, player_fields=PLAYER_FIELDS)
    # "true" and "0" are text, and must not come back as a checkbox's answer or a number.
    answers = {"shirt_size": "L", "rules": True, "photos": False, "notes": "true"}
    players: list[PassPlayer] = [
        {"gamertag": "0", "socials": {"twitter": "@ace", "over_18": True, "coach": False}},
        {"gamertag": "", "socials": {}},
    ]

    order = await order_pass(client, lan_pass, players=players, answers=answers)

    assert order.status_code == 200, order.text
    receipt = await client.get(f"/pass-orders/{order.json()['pass_order_id']}/receipt")
    assert receipt.status_code == 200, receipt.text
    assert receipt.json()["custom_fields"] == answers
    assert receipt.json()["player_info"] == players


async def test_the_api_schema_describes_pass_questions_and_answers(client: httpx.AsyncClient):
    schemas = (await client.get("/openapi.json")).json()["components"]["schemas"]
    tier, receipt = (schemas[name]["properties"] for name in ("EventPassesOut", "ReceiptOut"))

    question = {"$ref": "#/components/schemas/PassField"}
    answer = {"anyOf": [{"type": "string"}, {"type": "boolean"}]}
    assert tier["form_fields"]["items"] == question
    assert tier["player_fields"]["items"] == question
    assert schemas["PassField"]["required"] == ["key"]
    assert receipt["custom_fields"]["additionalProperties"] == answer
    assert receipt["player_info"]["items"]["additionalProperties"] == {
        "anyOf": [{"type": "string"}, {"type": "object", "additionalProperties": answer}]
    }
