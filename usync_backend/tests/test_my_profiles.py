import httpx

from tests.support.accounts import add_profile, create_account, turn_off_bracket_hosting


async def test_my_account_says_which_of_my_profiles_have_bracket_hosting_on(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    await turn_off_bracket_hosting(host)
    venue = await add_profile(host, "venue")

    me = await client.get("/users/me", headers=host.headers)

    assert me.status_code == 200, me.text
    assert {
        profile["public_id"]: profile["bracket_hosting"] for profile in me.json()["profiles"]
    } == {host.profile_public_id: False, venue.profile_public_id: True}


async def test_my_default_profile_says_whether_it_has_bracket_hosting_on(
    client: httpx.AsyncClient,
):
    host = await create_account("host")
    await turn_off_bracket_hosting(host)

    switched = await client.patch(
        "/users/me/default-profile", json={"type": "host"}, headers=host.headers
    )
    me = await client.get("/users/me", headers=host.headers)

    assert switched.status_code == 200, switched.text
    assert switched.json()["default_profile"]["bracket_hosting"] is False
    assert me.json()["default_profile"]["bracket_hosting"] is False


async def test_nobody_else_sees_whether_a_profile_has_bracket_hosting_on(
    client: httpx.AsyncClient,
):
    account = await create_account("player")
    await add_profile(account, "venue")

    page = await client.get(f"/users/profiles/{account.profile_public_id}")

    assert page.status_code == 200, page.text
    [other] = page.json()["others"]
    assert other["type"] == "venue"
    assert "bracket_hosting" not in other
