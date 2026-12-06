import asyncio
import contextlib
import os

import httpx
import pytest
from jwt import PyJWKClient

from main import app
from tests.support.accounts import create_account


# Both must fail. Run by test_setup.py; the file's name keeps them out of normal runs.
async def test_fetching_login_keys_which_the_app_lets_fail(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(app.state, "jwk_client", PyJWKClient(os.environ["SUPABASE_JWTK_URL"]))
    player = await create_account()
    response = await client.get("/wallet", headers=player.headers)
    assert response.status_code == 401


async def test_connecting_straight_to_an_address():
    with contextlib.suppress(OSError):
        async with asyncio.timeout(1):
            await asyncio.open_connection("192.0.2.1", 443)
