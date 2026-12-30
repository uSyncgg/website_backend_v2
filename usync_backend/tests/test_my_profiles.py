import httpx

from tests.support.accounts import add_profile, create_account, turn_off_bracket_hosting
from tests.support.responses import json_object


async def test_my_account_says_which_of_my_profiles_have_bracket_hosting_on(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    await turn_off_bracket_hosting(host)
    venue = await add_profile(host, "venue")

    me = json_object(await client.get("/users/me", headers=host.headers))

    assert {profile["public_id"]: profile["bracket_hosting"] for profile in me["profiles"]} == {
        host.profile_public_id: False,
        venue.profile_public_id: True,
    }


async def test_my_default_profile_says_whether_it_has_bracket_hosting_on(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    await turn_off_bracket_hosting(host)

    switched = json_object(
        await client.patch("/users/me/default-profile", json={"type": "host"}, headers=host.headers)
    )
    me = json_object(await client.get("/users/me", headers=host.headers))

    assert switched["default_profile"]["bracket_hosting"] is False
    assert me["default_profile"]["bracket_hosting"] is False


async def test_nobody_else_sees_whether_a_profile_has_bracket_hosting_on(
    client: httpx.AsyncClient,
):
    account = await create_account("player")
    await add_profile(account, "venue")

    page = json_object(await client.get(f"/users/profiles/{account.profile_public_id}"))

    [other] = page["others"]
    assert other["type"] == "venue"
    assert "bracket_hosting" not in other
