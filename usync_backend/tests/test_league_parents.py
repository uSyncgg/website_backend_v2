import asyncio
import re
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select

from app.models.host_data import LeagueParentEvents
from tests.support.accounts import Account, create_account, create_staff
from tests.support.audit_log import staff_actions_logged
from tests.support.event_images import (
    BUCKET_URL,
    DEFAULT_BANNER,
    IMAGES,
    OTHER_HEADER,
    EventImage,
    both_images,
    not_accepted_images,
    opened,
    picture,
    remove_parent_image,
    upload_parent_image,
    uploaded_to_parent,
)
from tests.support.fake_openai import FakeOpenAI
from tests.support.fake_supabase import FakeSupabase
from tests.support.league_parents import (
    LEAGUE_PARENTS,
    SCHOLARS_PAGE,
    delete_league_parent,
    edit_league_parent,
    new_league_parent,
    post_league_parent,
)
from tests.support.listings import create_league, create_league_parent
from tests.support.locks import requests_waiting, rows_held
from tests.support.responses import assert_refused, assert_refused_for, json_list, json_object

# uSync staff managing League Parents. How they're listed with their divisions is in
# test_listing_responses.

NOT_FOUND = "League parent not found."
HAS_DIVISIONS = (
    "This league parent has divisions, so it can't be deleted. Past and cancelled ones count too."
)
NAME_TAKEN = 'There\'s already a league parent called "Scholars League".'


@pytest.fixture
async def staff() -> Account:
    return await create_staff(can_manage_money=False)


async def add_division(
    *, group: str = "Scholars League", name: str = "Gold", cancelled_at: datetime | None = None
) -> uuid.UUID:
    return await create_league(
        name=name,
        path=f"/scholars-league/{name.lower()}",
        group=group,
        game="Halo",
        url="https://example.com",
        team_size="4v4",
        seasonality="Fall",
        region="NA",
        cancelled_at=cancelled_at,
    )


async def division_names(client: httpx.AsyncClient) -> list[str]:
    return [league["name"] for league in json_object(await client.get(SCHOLARS_PAGE))["leagues"]]


async def shown_images(client: httpx.AsyncClient) -> tuple[str, str]:
    page = json_object(await client.get(SCHOLARS_PAGE))
    return page["banner_img"], page["header_img"]


# ---- creating ----------------------------------------------------------------------------


async def test_staff_create_a_league_parent_and_its_page_is_live(
    client: httpx.AsyncClient, staff: Account
):
    parent = await new_league_parent(
        client,
        staff,
        name=" Scholars League ",
        leagueType="high_school",
        verified=True,
        seoTitle="Scholars League - Halo",
        seoDescription="High school Halo",
    )

    assert parent == {
        "id": parent["id"],
        "name": "Scholars League",
        "game": "Halo",
        "leagueType": "high_school",
        "verified": True,
        "path": "/scholars-league",
        "seoTitle": "Scholars League - Halo",
        "seoDescription": "High school Halo",
        "bannerImg": DEFAULT_BANNER,
        "headerImg": OTHER_HEADER,
    }
    assert json_object(await client.get(SCHOLARS_PAGE)) == {
        "event_id": None,
        "name": "Scholars League",
        "banner_img": DEFAULT_BANNER,
        "header_img": OTHER_HEADER,
        "verified": True,
        "path": "/scholars-league",
        "game": "Halo",
        "leagues": [],
        "is_hs": True,
        "is_college": False,
        "seo_title": "Scholars League - Halo",
        "seo_description": "High school Halo",
    }


@pytest.mark.parametrize(
    ("league_type", "is_hs", "is_college"),
    [("standard", False, False), ("high_school", True, False), ("collegiate", False, True)],
)
async def test_a_league_parent_has_one_league_type(
    client: httpx.AsyncClient, staff: Account, league_type: str, is_hs: bool, is_college: bool
):
    parent = await new_league_parent(client, staff, leagueType=league_type)

    page = json_object(await client.get(SCHOLARS_PAGE))
    assert (page["is_hs"], page["is_college"]) == (is_hs, is_college)
    assert (parent["leagueType"], parent["verified"]) == (league_type, False)
    assert (parent["seoTitle"], parent["seoDescription"]) == (None, None)


async def test_every_problem_with_a_new_league_parent_is_reported_at_once(
    client: httpx.AsyncClient, staff: Account
):
    nothing = await client.post(LEAGUE_PARENTS, json={}, headers=staff.headers)
    unusable = await post_league_parent(
        client, staff, name="  ", game="chess", leagueType="esports", seoTitle="x" * 201
    )

    assert_refused_for(
        nothing,
        {
            "name": "Give the league parent a name.",
            "game": "Pick one of the supported games.",
            "leagueType": "Pick a league type.",
        },
    )
    assert_refused_for(
        unusable,
        {
            "name": "Give the league parent a name.",
            "game": "Pick one of the supported games.",
            "leagueType": "The league type you entered can't be used. Enter it again.",
            "seoTitle": "The seo title you entered can't be used. Enter it again.",
        },
    )


async def test_two_league_parents_cant_have_the_same_name(
    client: httpx.AsyncClient, staff: Account
):
    await new_league_parent(client, staff)
    other = await new_league_parent(client, staff, name="Other League", game="valorant")

    assert_refused_for(
        await post_league_parent(client, staff, name="scholars league", game="valorant"),
        {"name": NAME_TAKEN},
    )
    assert_refused_for(
        await edit_league_parent(client, staff, other["id"], name="Scholars League"),
        {"name": NAME_TAKEN},
    )


async def test_of_two_created_at_once_with_the_same_name_only_one_is(
    client: httpx.AsyncClient, staff: Account
):
    responses = await asyncio.gather(*(post_league_parent(client, staff) for _ in range(3)))

    assert sorted(response.status_code for response in responses) == [201, 422, 422]


@pytest.mark.parametrize("slash", ["", "/"])
async def test_a_new_url_avoids_the_games_league_parents_and_leagues(
    client: httpx.AsyncClient, staff: Account, slash: str
):
    await create_league_parent(name="Old", game="Halo", path=f"{slash}scholars-league")
    await create_league(
        name="Ladder",
        path="/ladder",
        game="Halo",
        url="https://example.com",
        team_size="4v4",
        seasonality="Fall",
        region="NA",
    )

    beside_parent = await new_league_parent(client, staff)
    beside_league = await new_league_parent(client, staff, name="Ladder")
    in_other_game = await new_league_parent(client, staff, name="Ladder!", game="valorant")

    assert re.fullmatch(r"/scholars-league-[a-z0-9]{5}", beside_parent["path"])
    assert re.fullmatch(r"/ladder-[a-z0-9]{5}", beside_league["path"])
    assert in_other_game["path"] == "/ladder"


# ---- editing -----------------------------------------------------------------------------


async def test_staff_edit_everything_but_the_url(client: httpx.AsyncClient, staff: Account):
    parent = await new_league_parent(client, staff, seoTitle="Old title", verified=True)

    edited = json_object(
        await edit_league_parent(
            client,
            staff,
            parent["id"],
            name="Academy League",
            game="valorant",
            leagueType="collegiate",
            verified=False,
            seoTitle=None,
            seoDescription="College Valorant",
        )
    )

    assert edited == parent | {
        "name": "Academy League",
        "game": "Valorant",
        "leagueType": "collegiate",
        "verified": False,
        "seoTitle": None,
        "seoDescription": "College Valorant",
    }
    read = await client.get(f"{LEAGUE_PARENTS}/{parent['id']}", headers=staff.headers)
    assert json_object(read) == edited
    page = json_object(await client.get("/events/leagues/Valorant/scholars-league/information"))
    assert (page["name"], page["is_college"]) == ("Academy League", True)
    assert (await client.get(SCHOLARS_PAGE)).status_code == 404

    url = await edit_league_parent(client, staff, parent["id"], path="/elsewhere")
    assert url.status_code == 422


async def test_fields_that_arent_sent_stay_and_needed_ones_cant_be_cleared(
    client: httpx.AsyncClient, staff: Account
):
    parent = await new_league_parent(client, staff, verified=True, seoTitle="Title")

    edited = json_object(
        await edit_league_parent(client, staff, parent["id"], leagueType="collegiate")
    )
    cleared = await edit_league_parent(
        client, staff, parent["id"], name=None, game=None, leagueType=None, verified=None
    )

    assert edited == parent | {"leagueType": "collegiate"}
    assert_refused_for(
        cleared,
        {
            "name": "Give the league parent a name.",
            "game": "Pick one of the supported games.",
            "leagueType": "Pick a league type.",
            "verified": "Say whether the league parent is verified.",
        },
    )


async def test_renaming_a_league_parent_carries_its_divisions_along(
    client: httpx.AsyncClient, staff: Account
):
    parent = await new_league_parent(client, staff)
    await new_league_parent(client, staff, name="Other League")
    await add_division()
    await add_division(name="Silver", cancelled_at=datetime.now(UTC))
    await add_division(name="Bronze", group="Other League")

    json_object(await edit_league_parent(client, staff, parent["id"], name="Academy League"))

    page = json_object(await client.get(SCHOLARS_PAGE))
    assert page["name"] == "Academy League"
    assert [(league["name"], league["group"]) for league in page["leagues"]] == [
        ("Gold", "Academy League")
    ]
    listed = json_list(await client.get("/events/leagues/Halo"))
    assert {
        parent["name"]: [league["name"] for league in parent["leagues"]] for parent in listed
    } == {"Academy League": ["Gold"], "Other League": ["Bronze"]}
    silver = json_object(
        await client.get("/events/leagues/Halo/scholars-league/silver/information")
    )
    assert silver["group"] == "Academy League"


async def test_only_the_letter_case_of_a_name_can_change(client: httpx.AsyncClient, staff: Account):
    parent = await new_league_parent(client, staff)
    await add_division()

    json_object(await edit_league_parent(client, staff, parent["id"], name="SCHOLARS League"))

    assert await division_names(client) == ["Gold"]


async def test_the_game_cant_change_while_there_are_divisions(
    client: httpx.AsyncClient, staff: Account
):
    parent = await new_league_parent(client, staff)
    await add_division(cancelled_at=datetime.now(UTC))

    refused = await edit_league_parent(client, staff, parent["id"], game="valorant", name="New")
    json_object(await edit_league_parent(client, staff, parent["id"], game="halo", name="New"))

    assert_refused_for(
        refused, {"game": "This league parent has divisions, so its game can't change."}
    )
    assert json_object(await client.get(SCHOLARS_PAGE))["name"] == "New"


async def test_the_game_cant_change_to_one_where_its_url_is_taken(
    client: httpx.AsyncClient, staff: Account
):
    parent = await new_league_parent(client, staff)
    await create_league_parent(name="Taken", game="Valorant", path="scholars-league")

    assert_refused_for(
        await edit_league_parent(client, staff, parent["id"], game="valorant"),
        {"game": "Another league in this game already has this league parent's URL."},
    )


# ---- deleting ----------------------------------------------------------------------------


@pytest.mark.parametrize("cancelled_at", [None, datetime(2026, 1, 1, tzinfo=UTC)])
async def test_a_league_parent_with_divisions_cant_be_deleted(
    client: httpx.AsyncClient, staff: Account, cancelled_at: datetime | None
):
    parent = await new_league_parent(client, staff)
    await add_division(cancelled_at=cancelled_at)

    assert_refused(await delete_league_parent(client, staff, parent["id"]), 409, HAS_DIVISIONS)

    assert json_object(await client.get(SCHOLARS_PAGE))["name"] == "Scholars League"


async def test_nothing_of_a_deleted_league_parent_is_left(
    client: httpx.AsyncClient, staff: Account, storage: FakeSupabase
):
    parent = await new_league_parent(client, staff)
    host = await create_account("host")
    for image in IMAGES:
        await uploaded_to_parent(client, staff, parent["id"], image)

    deleted = await delete_league_parent(client, staff, parent["id"])

    assert deleted.status_code == 204, deleted.text
    assert storage.files == {}
    assert (await client.get(SCHOLARS_PAGE)).status_code == 404
    listed = await client.get("/admin/events", headers=staff.headers)
    assert json_object(listed)["events"] == []
    claim = await client.get(f"/host/event-claims/events/{parent['id']}", headers=host.headers)
    assert claim.status_code == 404
    assert_refused(await delete_league_parent(client, staff, parent["id"]), 404, NOT_FOUND)
    # Its name and URL are free again.
    assert (await new_league_parent(client, staff))["path"] == "/scholars-league"


# ---- images ------------------------------------------------------------------------------


async def test_staff_upload_replace_and_remove_its_images(
    client: httpx.AsyncClient, staff: Account, storage: FakeSupabase
):
    parent = await new_league_parent(client, staff)

    await uploaded_to_parent(client, staff, parent["id"], "banner")
    banner = await uploaded_to_parent(client, staff, parent["id"], "banner", picture(1200, 600))
    header = await uploaded_to_parent(client, staff, parent["id"], "header", picture(3840, 1200))

    assert banner.startswith(f"{BUCKET_URL}/{parent['id']}/")
    assert await shown_images(client) == (banner, header)
    assert opened(storage.file_at(banner)).size == (512, 512)
    assert opened(storage.file_at(header)).size == (1920, 600)
    assert len(storage.files) == 2

    removed = json_object(await remove_parent_image(client, staff, parent["id"], "banner"))
    assert removed == {"bannerImg": None, "headerImg": header}
    assert await shown_images(client) == (DEFAULT_BANNER, header)
    json_object(await remove_parent_image(client, staff, parent["id"], "header"))
    assert await shown_images(client) == (DEFAULT_BANNER, OTHER_HEADER)
    assert storage.files == {}


@both_images
@not_accepted_images
async def test_a_file_that_isnt_accepted_changes_nothing(
    client: httpx.AsyncClient,
    staff: Account,
    storage: FakeSupabase,
    image: EventImage,
    file: bytes,
    status_code: int,
    detail: str,
):
    parent = await new_league_parent(client, staff)

    refused = await upload_parent_image(client, staff, parent["id"], image, file)

    assert_refused(refused, status_code, detail)
    assert storage.files == {}


async def test_an_image_moderation_flags_isnt_saved(
    client: httpx.AsyncClient, staff: Account, storage: FakeSupabase, fake_openai: FakeOpenAI
):
    parent = await new_league_parent(client, staff)
    fake_openai.flags_everything = True

    refused = await upload_parent_image(client, staff, parent["id"], "banner")

    assert_refused(refused, 422, "This image is not allowed. Please upload another.")
    assert storage.files == {}


async def test_images_shared_with_other_listings_are_never_deleted(
    client: httpx.AsyncClient, staff: Account, storage: FakeSupabase
):
    shared = {image: f"{BUCKET_URL}/Frag%20Fest/{image}.webp" for image in IMAGES}
    for image in IMAGES:
        storage.files[f"event_images/Frag Fest/{image}.webp"] = picture()
    parent_id = await create_league_parent(
        name="Scholars League",
        game="Halo",
        path="scholars-league",
        banner_img=shared["banner"],
        header_img=shared["header"],
    )
    assert await shown_images(client) == (shared["banner"], shared["header"])

    json_object(await remove_parent_image(client, staff, parent_id, "banner"))
    assert (await delete_league_parent(client, staff, parent_id)).status_code == 204

    assert len(storage.files) == 2


async def test_a_league_parent_deleted_during_an_upload_leaves_no_file(
    client: httpx.AsyncClient, staff: Account, storage: FakeSupabase
):
    parent = await new_league_parent(client, staff)

    async def delete() -> None:
        assert (await delete_league_parent(client, staff, parent["id"])).status_code == 204

    storage.before_uploaded = delete

    refused = await upload_parent_image(client, staff, parent["id"], "banner")

    assert_refused(refused, 404, NOT_FOUND)
    assert storage.files == {}


async def test_no_public_page_shows_a_missing_image(client: httpx.AsyncClient):
    await create_league_parent(
        name="Scholars League", game="Halo", path="scholars-league", verified=True
    )
    await add_division()

    for url in (SCHOLARS_PAGE, "/events/leagues/Halo", "/events/Halo/verified"):
        shown = (await client.get(url)).text
        assert DEFAULT_BANNER in shown and OTHER_HEADER in shown, url
        assert f"{BUCKET_URL}" in shown and '_img":"pending"' not in shown, url


# ---- who, the audit log, and caches ------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", ""),
        ("GET", "/{id}"),
        ("PATCH", "/{id}"),
        ("DELETE", "/{id}"),
        ("PUT", "/{id}/images/banner"),
        ("DELETE", "/{id}/images/banner"),
    ],
)
async def test_everyone_but_staff_is_refused(
    client: httpx.AsyncClient, staff: Account, method: str, path: str
):
    parent = await new_league_parent(client, staff)
    host = await create_account("host")
    url = LEAGUE_PARENTS + path.format(id=parent["id"])

    assert_refused(await client.request(method, url, headers=host.headers), 403, "Admins only")
    assert (await client.request(method, url)).status_code == 401

    assert json_object(await client.get(SCHOLARS_PAGE))["name"] == "Scholars League"


async def test_an_unknown_league_parent_isnt_found(client: httpx.AsyncClient, staff: Account):
    # An event isn't a League Parent, even with its own id.
    event_id = await create_league(
        name="Ladder",
        path="/ladder",
        game="Halo",
        url="https://example.com",
        team_size="4v4",
        seasonality="Fall",
        region="NA",
    )
    for unknown in (event_id, uuid.uuid4()):
        for response in (
            await client.get(f"{LEAGUE_PARENTS}/{unknown}", headers=staff.headers),
            await edit_league_parent(client, staff, unknown, name="New"),
            await delete_league_parent(client, staff, unknown),
            await upload_parent_image(client, staff, unknown, "banner"),
            await remove_parent_image(client, staff, unknown, "banner"),
        ):
            assert_refused(response, 404, NOT_FOUND)


async def test_every_change_is_in_the_audit_log(
    client: httpx.AsyncClient, staff: Account, storage: FakeSupabase
):
    parent = await new_league_parent(client, staff)
    about = {"league_parent_id": parent["id"], "name": "Scholars League"}
    await edit_league_parent(
        client, staff, parent["id"], name="Academy League", verified=True, game="halo"
    )
    await edit_league_parent(client, staff, parent["id"], name="Scholars League")
    # Changes nothing, so there's nothing to log.
    await edit_league_parent(client, staff, parent["id"], name="Scholars League")
    banner = await uploaded_to_parent(client, staff, parent["id"], "banner")
    await remove_parent_image(client, staff, parent["id"], "banner")
    await delete_league_parent(client, staff, parent["id"])

    [(who, created)] = await staff_actions_logged("league_parent_create")
    assert who == staff.email
    assert created == about | {
        "game": "Halo",
        "path": "/scholars-league",
        "league_type": "standard",
        "verified": False,
        "seo_title": None,
        "seo_description": None,
        "banner_img": None,
        "header_img": None,
    }
    edits = [details for _, details in await staff_actions_logged("league_parent_edit")]
    assert edits == [
        about
        | {
            "name": "Academy League",
            "old_name": "Scholars League",
            "new_name": "Academy League",
            "old_verified": False,
            "new_verified": True,
        },
        about | {"old_name": "Academy League", "new_name": "Scholars League"},
        about | {"old_banner_img": None, "new_banner_img": banner},
        about | {"old_banner_img": banner, "new_banner_img": None},
    ]
    assert await staff_actions_logged("league_parent_delete") == [(staff.email, about)]


async def test_every_change_shows_in_the_cached_pages_right_away(
    client: httpx.AsyncClient, staff: Account, storage: FakeSupabase
):
    async def cached() -> tuple[list[tuple[str, str]], bool]:
        verified = json_object(await client.get("/events/Halo/verified"))
        sitemap = (await client.get("/sitemap.xml")).text
        return (
            [(shown["name"], shown["banner_img"]) for shown in verified["league_parent_events"]],
            "https://www.usync.gg/games/Halo/scholars-league<" in sitemap,
        )

    assert await cached() == ([], False)
    parent = await new_league_parent(client, staff, verified=True)
    assert await cached() == ([("Scholars League", DEFAULT_BANNER)], True)
    await edit_league_parent(client, staff, parent["id"], name="Academy League")
    assert await cached() == ([("Academy League", DEFAULT_BANNER)], True)
    banner = await uploaded_to_parent(client, staff, parent["id"], "banner")
    assert await cached() == ([("Academy League", banner)], True)
    await delete_league_parent(client, staff, parent["id"])
    assert await cached() == ([], False)


async def test_a_league_parent_renamed_while_its_image_changes_keeps_both(
    client: httpx.AsyncClient, staff: Account, storage: FakeSupabase
):
    parent = await new_league_parent(client, staff)
    this_parent = select(LeagueParentEvents).where(LeagueParentEvents.id == uuid.UUID(parent["id"]))

    async with rows_held(this_parent):
        rename = asyncio.create_task(
            edit_league_parent(client, staff, parent["id"], name="Academy League")
        )
        upload = asyncio.create_task(uploaded_to_parent(client, staff, parent["id"], "banner"))
        await requests_waiting(2)
    json_object(await rename)
    banner = await upload

    page = json_object(await client.get(SCHOLARS_PAGE))
    assert (page["name"], page["banner_img"]) == ("Academy League", banner)
