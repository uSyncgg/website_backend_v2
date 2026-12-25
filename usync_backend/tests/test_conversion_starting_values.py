import httpx

from tests.support.accounts import create_account
from tests.support.converting import TOURNAMENT_PAGE, listed_tournament, starting_values
from tests.support.responses import json_object

# What the Convert to Hosted form starts with, from the listing. Who may see it, and in which
# stages, is in test_event_permissions.py and test_event_stages.py.


async def test_the_form_starts_with_what_a_listed_tournament_says(client: httpx.AsyncClient):
    host = await create_account("host")
    event_id = await listed_tournament(
        client,
        host,
        game="call_of_duty",
        gameTitle="black_ops_7",
        gameMode="hardpoint",
        teamSize="4v4",
        bestOf=7,
        platform="console_only",
    )
    listed = json_object(await client.get(TOURNAMENT_PAGE))

    values = json_object(await starting_values(client, event_id, host))

    assert values == {
        "hostProfile": host.profile_public_id,
        "entryFeeCents": 0,
        "teamSize": "4v4",
        "gameTitle": "black_ops_7",
        "gameMode": "hardpoint",
        "bestOf": 7,
        "platform": "console_only",
        "prizeCents": None,
        "prizeBasis": None,
    }
    assert json_object(await client.get(TOURNAMENT_PAGE)) == listed
