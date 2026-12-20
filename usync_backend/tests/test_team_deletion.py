import httpx

from tests.support.hosted_events import Team, live_event


async def test_a_team_playing_in_a_live_bracket_cant_be_deleted(client: httpx.AsyncClient):
    event, entries = await live_event(client)
    team = entries[0].team

    response = await delete_team(client, team)

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == (
        f"{team.name} is playing in {event.name}. Finish or withdraw before deleting the team."
    )
    assert (await client.get(f"/teams/{team.public_id}")).status_code == 200


async def delete_team(client: httpx.AsyncClient, team: Team) -> httpx.Response:
    return await client.delete(f"/teams/{team.public_id}", headers=team.captain.headers)
