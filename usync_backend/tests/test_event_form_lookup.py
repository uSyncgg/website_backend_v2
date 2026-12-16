import httpx

# The API drops any field its response types leave out, without an error. So these check exactly
# what the event form's lookup contains. Migrations add its rows, and tests keep them.


async def test_the_event_form_gets_each_games_titles_modes_and_rulesets(client: httpx.AsyncClient):
    meta = await client.get("/brackets/meta")

    assert meta.status_code == 200, meta.text
    assert set(meta.json()) == {"games", "formats"}
    games = {game["key"]: game for game in meta.json()["games"]}
    call_of_duty = games["call_of_duty"]
    assert set(call_of_duty) == {"key", "name", "titles", "modes", "rulesets"}
    assert call_of_duty["name"] == "Call of Duty"
    assert call_of_duty["titles"][0] == {
        "key": "modern_warfare_4",
        "name": "Modern Warfare 4",
        "year": 2026,
        "modes": ["hardpoint", "search_and_destroy"],
    }
    assert call_of_duty["modes"] == [
        {"key": "hardpoint", "name": "Hardpoint"},
        {"key": "search_and_destroy", "name": "Search and Destroy"},
    ]
    general, _, for_one_title, *_ = call_of_duty["rulesets"]
    assert general == {
        "key": "cdl",
        "name": "CDL Competitive Settings",
        "url": "https://callofdutyleague.com/en-us/competitive-settings",
        "title": None,
    }
    assert for_one_title == {
        "key": "codagent_mw4",
        "name": "CodAgent – Modern Warfare 4",
        "url": "https://esportsagent.gg/rules/modern-warfare-4",
        "title": "modern_warfare_4",
    }
    assert games["valorant"] == {
        "key": "valorant",
        "name": "Valorant",
        "titles": [],
        "modes": [],
        "rulesets": [],
    }


async def test_the_event_form_gets_each_formats_description_and_limits(client: httpx.AsyncClient):
    meta = await client.get("/brackets/meta")

    assert meta.status_code == 200, meta.text
    formats = {format_["key"]: format_ for format_ in meta.json()["formats"]}
    for format_ in formats.values():
        assert set(format_) == {"key", "label", "description", "hasFinal", "minEntrants"}
        assert format_["label"]
        assert format_["description"]
        assert format_["minEntrants"] >= 2
    assert formats["single_elim"]["hasFinal"] is True
    assert formats["round_robin"]["hasFinal"] is False


async def test_the_api_schema_describes_the_event_forms_lookup(client: httpx.AsyncClient):
    schemas = (await client.get("/openapi.json")).json()["components"]["schemas"]

    def items(name: str, key: str) -> dict[str, str]:
        listed: dict[str, str] = schemas[name]["properties"][key]["items"]
        return listed

    assert items("MetaOut", "games") == {"$ref": "#/components/schemas/GameMeta"}
    assert items("MetaOut", "formats") == {"$ref": "#/components/schemas/FormatMeta"}
    assert items("GameMeta", "titles") == {"$ref": "#/components/schemas/TitleMeta"}
    assert items("GameMeta", "modes") == {"$ref": "#/components/schemas/ModeMeta"}
    assert items("GameMeta", "rulesets") == {"$ref": "#/components/schemas/RulesetMeta"}
