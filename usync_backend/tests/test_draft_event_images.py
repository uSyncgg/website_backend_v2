import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from PIL import Image

from app.services.sweeper import sweep_once
from tests.support.accounts import Account, create_account, set_verified
from tests.support.event_drafts import (
    LISTED_LAN,
    LISTED_TOURNAMENT,
    age_draft,
    draft_ids,
    publish_draft,
    save,
    saved_form,
    start_draft,
    start_outdated_draft,
)
from tests.support.event_images import (
    DEFAULT_BANNER,
    LAN_HEADER,
    OTHER_HEADER,
    EventImage,
    opened,
    picture,
    remove_image,
    saved,
    upload_image,
)
from tests.support.fake_openai import FakeOpenAI
from tests.support.fake_supabase import FakeSupabase
from tests.support.hosted_events import event_page, hosted_events
from tests.support.information_pages import LAN_PAGE, TOURNAMENT_PAGE
from tests.support.listings import create_league
from tests.support.outside_services import OutsideServices
from tests.support.passes import create_lan
from tests.support.responses import assert_refused, json_list, json_object

# A Draft Event's Banner and Header Images, and what an event shows with and without them.

HOSTED_LAN: dict[str, Any] = {
    "hosting": "hosted",
    "name": "Friday Cup",
    "eventType": "lan",
    "game": "halo",
    "gameTitle": "halo_3",
    "format": "single_elim",
    "teamSize": "4v4",
    "bestOf": 3,
    "venue": "Columbus, OH",
    "startsAt": "2030-01-01T18:00:00Z",
}
NOT_FOUND = "Draft event not found."

both_images = pytest.mark.parametrize("image", ["banner", "header"])


@pytest.fixture(autouse=True)
def storage(outside_services: OutsideServices) -> FakeSupabase:
    supabase = FakeSupabase()
    outside_services.allow("supabase.invalid", supabase)
    return supabase


async def uploaded(
    client: httpx.AsyncClient,
    host: Account,
    draft_id: str,
    image: EventImage,
    file: bytes | None = None,
) -> str:
    """The uploaded image's URL."""

    images = json_object(await upload_image(client, host, draft_id, image, file))
    url: str = images[f"{image}Img"]
    return url


async def publish(client: httpx.AsyncClient, host: Account, draft_id: str) -> None:
    json_object(await publish_draft(client, host, draft_id))


# ---- uploading -------------------------------------------------------------------------


async def test_a_banner_image_is_cropped_to_a_centred_square(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    host = await create_account("host")
    draft_id = await start_draft(client, host)
    artwork = Image.new("RGB", (1200, 600), "red")
    artwork.paste("blue", (300, 0, 900, 600))

    url = await uploaded(client, host, draft_id, "banner", saved(artwork))

    stored = opened(storage.file_at(url))
    assert (stored.format, stored.size) == ("WEBP", (512, 512))
    assert _is_blue(stored, 5, 256) and _is_blue(stored, 506, 256)
    assert await saved_form(client, host, draft_id) == {"bannerImg": url}


def _is_blue(image: Image.Image, x: int, y: int) -> bool:
    pixel = image.convert("RGB").getpixel((x, y))
    assert isinstance(pixel, tuple)
    red, _, blue = pixel
    return blue > 200 and red < 50


@pytest.mark.parametrize(
    ("size", "stored_size"),
    [((3840, 1200), (1920, 600)), ((1000, 300), (1000, 300)), ((500, 3000), (500, 3000))],
    ids=["too wide", "small", "tall"],
)
async def test_a_header_image_is_shrunk_to_fit_and_keeps_its_shape(
    client: httpx.AsyncClient,
    storage: FakeSupabase,
    size: tuple[int, int],
    stored_size: tuple[int, int],
):
    host = await create_account("host")
    draft_id = await start_draft(client, host)

    url = await uploaded(client, host, draft_id, "header", picture(*size))

    stored = opened(storage.file_at(url))
    assert (stored.format, stored.size) == ("WEBP", stored_size)
    assert await saved_form(client, host, draft_id) == {"headerImg": url}


@both_images
async def test_where_a_photo_was_taken_isnt_stored(
    client: httpx.AsyncClient, storage: FakeSupabase, image: EventImage
):
    host = await create_account("host")
    draft_id = await start_draft(client, host)
    photo = opened(picture(file_type="JPEG"))
    gps, latitude = 0x8825, 2
    exif = photo.getexif()
    exif[gps] = {latitude: (39.0, 57.0, 0.0)}
    file = saved(photo, "JPEG", exif=exif)
    assert opened(file).getexif().get_ifd(gps)

    url = await uploaded(client, host, draft_id, image, file)

    assert not opened(storage.file_at(url)).getexif()


@pytest.mark.parametrize("file_type", ["JPEG", "PNG", "WEBP"])
async def test_every_accepted_file_type_can_be_uploaded(client: httpx.AsyncClient, file_type: str):
    host = await create_account("host")
    draft_id = await start_draft(client, host)

    url = await uploaded(client, host, draft_id, "banner", picture(file_type=file_type))

    assert await saved_form(client, host, draft_id) == {"bannerImg": url}


@both_images
@pytest.mark.parametrize(
    ("file", "status_code", "detail"),
    [
        (b"0" * (5 * 1024 * 1024 + 1), 413, "Image size is too large"),
        (picture(file_type="GIF"), 422, "Invalid image"),
        (b"not an image", 422, "Invalid image"),
    ],
    ids=["too big", "GIF", "not an image"],
)
async def test_a_file_that_isnt_an_accepted_image_is_refused(
    client: httpx.AsyncClient,
    storage: FakeSupabase,
    image: EventImage,
    file: bytes,
    status_code: int,
    detail: str,
):
    host = await create_account("host")
    draft_id = await start_draft(client, host)

    refused = await upload_image(client, host, draft_id, image, file)

    assert_refused(refused, status_code, detail)
    assert storage.files == {}
    assert await saved_form(client, host, draft_id) == {}


@both_images
async def test_a_flagged_image_is_refused_and_nothing_changes(
    client: httpx.AsyncClient, storage: FakeSupabase, fake_openai: FakeOpenAI, image: EventImage
):
    host = await create_account("host")
    draft_id = await start_draft(client, host)
    url = await uploaded(client, host, draft_id, image)
    files = dict(storage.files)
    fake_openai.flags_everything = True

    refused = await upload_image(client, host, draft_id, image)

    assert_refused(refused, 422, "This image is not allowed. Please upload another.")
    assert storage.files == files
    assert await saved_form(client, host, draft_id) == {f"{image}Img": url}


async def test_an_image_that_cant_be_stored_leaves_the_draft_as_it_was(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    host = await create_account("host")
    draft_id = await start_draft(client, host, name="Friday Cup")
    storage.is_down = True

    refused = await upload_image(client, host, draft_id, "banner")

    assert_refused(refused, 502, "Could not save the image. Try again.")
    assert await saved_form(client, host, draft_id) == {"name": "Friday Cup"}


@both_images
async def test_another_accounts_draft_event_isnt_found(
    client: httpx.AsyncClient, storage: FakeSupabase, fake_openai: FakeOpenAI, image: EventImage
):
    host, other_host = await create_account("host"), await create_account("host")
    draft_id = await start_draft(client, host)
    url = await uploaded(client, host, draft_id, image)
    moderated, files = fake_openai.moderation_calls, dict(storage.files)

    assert_refused(await upload_image(client, other_host, draft_id, image), 404, NOT_FOUND)
    assert_refused(await remove_image(client, other_host, draft_id, image), 404, NOT_FOUND)

    assert (fake_openai.moderation_calls, storage.files) == (moderated, files)
    assert await saved_form(client, host, draft_id) == {f"{image}Img": url}


@pytest.mark.parametrize("field", ["bannerImg", "headerImg"])
async def test_the_draft_form_refuses_image_links(client: httpx.AsyncClient, field: str):
    host = await create_account("host")
    draft_id = await start_draft(client, host)
    link = {field: "https://example.gg/artwork.png"}

    started = await client.post("/event-drafts", json=link, headers=host.headers)

    assert started.status_code == 422, started.text
    assert (await save(client, host, draft_id, **link)).status_code == 422
    assert await draft_ids(client, host) == [draft_id]
    assert await saved_form(client, host, draft_id) == {}


async def test_an_image_link_from_before_uploads_is_never_shown(client: httpx.AsyncClient):
    host = await create_account("host")
    link = "https://example.gg/artwork.png"
    form = LISTED_TOURNAMENT | {"hostProfile": host.profile_public_id}
    draft_id = await start_outdated_draft(host, form | {"bannerImg": link, "headerImg": link})
    await set_verified(host)

    assert await saved_form(client, host, draft_id) == form
    await publish(client, host, draft_id)

    page = json_object(await client.get(TOURNAMENT_PAGE))
    assert (page["banner_img"], page["header_img"]) == (DEFAULT_BANNER, OTHER_HEADER)


async def test_saving_the_form_keeps_the_images(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_draft(client, host)
    banner = await uploaded(client, host, draft_id, "banner")
    header = await uploaded(client, host, draft_id, "header")

    await save(client, host, draft_id, name="Friday Cup")

    form = {"name": "Friday Cup", "bannerImg": banner, "headerImg": header}
    assert await saved_form(client, host, draft_id) == form


async def test_an_upload_restarts_the_drafts_30_days(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_draft(client, host)
    await age_draft(draft_id, days=31)
    await uploaded(client, host, draft_id, "banner")

    await sweep_once()

    assert await draft_ids(client, host) == [draft_id]


# ---- what an event shows ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("form", "url", "default_header"),
    [(LISTED_LAN, LAN_PAGE, LAN_HEADER), (LISTED_TOURNAMENT, TOURNAMENT_PAGE, OTHER_HEADER)],
    ids=["LAN", "tournament"],
)
async def test_a_listed_event_shows_its_images_the_header_only_while_verified(
    client: httpx.AsyncClient, form: dict[str, Any], url: str, default_header: str
):
    host = await create_account("host")
    draft_id = await start_draft(client, host, **form, hostProfile=host.profile_public_id)
    banner = await uploaded(client, host, draft_id, "banner")
    header = await uploaded(client, host, draft_id, "header")
    await publish(client, host, draft_id)

    async def shown() -> tuple[str, str, bool]:
        page = json_object(await client.get(url))
        return page["banner_img"], page["header_img"], page["header_img_is_default"]

    assert await shown() == (banner, default_header, True)
    await set_verified(host)
    assert await shown() == (banner, header, False)
    await set_verified(host, False)
    assert await shown() == (banner, default_header, True)


async def test_a_hosted_event_shows_its_images_wherever_its_shown(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_draft(client, host, **HOSTED_LAN, hostProfile=host.profile_public_id)
    banner = await uploaded(client, host, draft_id, "banner")
    header = await uploaded(client, host, draft_id, "header")
    await publish(client, host, draft_id)

    async def shown() -> list[tuple[str, str, bool]]:
        mine = await hosted_events(client, host)
        on_game_page = await client.get(
            "/brackets/discover", params={"game": "halo", "type": "lan"}
        )
        events = [await event_page(client, mine[0]["id"]), *mine]
        events += json_object(on_game_page)["events"]
        information = json_object(await client.get(LAN_PAGE))
        return [
            *(
                (each["bannerImg"], each["headerImg"], each["headerImgIsDefault"])
                for each in events
            ),
            (
                information["banner_img"],
                information["header_img"],
                information["header_img_is_default"],
            ),
        ]

    assert await shown() == [(banner, LAN_HEADER, True)] * 4
    await set_verified(host)
    assert await shown() == [(banner, header, False)] * 4


async def test_a_verified_event_without_images_shows_the_defaults(client: httpx.AsyncClient):
    host = await create_account("host")
    await set_verified(host)
    draft_id = await start_draft(client, host, **LISTED_LAN, hostProfile=host.profile_public_id)
    await publish(client, host, draft_id)

    [lan] = json_list(await client.get("/events/lans/Halo"))

    assert (lan["banner_img"], lan["header_img"]) == (DEFAULT_BANNER, LAN_HEADER)
    assert (lan["verified"], lan["header_img_is_default"]) == (True, True)


@pytest.mark.parametrize("folder", ["General%20Headers", "General Headers"])
async def test_usyncs_shared_headers_count_as_the_default(client: httpx.AsyncClient, folder: str):
    shared = f"https://project.supabase.co/storage/v1/object/public/event_images/{folder}/a.webp"
    await create_lan(name="Friday Cup", path="/friday-cup", verified=True, header_img=shared)

    page = json_object(await client.get(LAN_PAGE))

    assert (page["header_img"], page["header_img_is_default"]) == (LAN_HEADER, True)


async def test_a_league_shows_its_own_images_or_the_defaults(client: httpx.AsyncClient):
    league = {
        "game": "Halo",
        "url": "https://example.com",
        "team_size": "4v4",
        "seasonality": "Fall",
        "region": "NA",
        "verified": True,
    }
    images = {"banner_img": "https://example.gg/b.webp", "header_img": "https://example.gg/h.webp"}
    await create_league(name="Plain", path="/plain", **league)
    await create_league(name="Illustrated", path="/illustrated", **league, **images)

    listed = json_list(await client.get("/events/leagues/Halo"))

    assert {
        each["name"]: (each["banner_img"], each["header_img"], each["header_img_is_default"])
        for each in listed
    } == {
        "Plain": (DEFAULT_BANNER, OTHER_HEADER, True),
        "Illustrated": (images["banner_img"], images["header_img"], False),
    }


# ---- cleanup ---------------------------------------------------------------------------


@both_images
@pytest.mark.parametrize("change", ["replaced", "removed"])
async def test_an_image_no_longer_used_is_deleted(
    client: httpx.AsyncClient, storage: FakeSupabase, image: EventImage, change: str
):
    host = await create_account("host")
    draft_id = await start_draft(client, host)
    kept_image: EventImage = "header" if image == "banner" else "banner"
    kept = {f"{kept_image}Img": await uploaded(client, host, draft_id, kept_image)}
    await uploaded(client, host, draft_id, image)

    if change == "replaced":
        kept[f"{image}Img"] = await uploaded(client, host, draft_id, image)
    else:
        images = json_object(await remove_image(client, host, draft_id, image))
        assert images == {"bannerImg": None, "headerImg": None} | kept

    assert await saved_form(client, host, draft_id) == kept
    assert len(storage.files) == len(kept)
    assert all(storage.file_at(url) for url in kept.values())


async def test_removing_an_image_that_isnt_there_changes_nothing(client: httpx.AsyncClient):
    host = await create_account("host")
    draft_id = await start_draft(client, host, name="Friday Cup")

    images = json_object(await remove_image(client, host, draft_id, "banner"))

    assert images == {"bannerImg": None, "headerImg": None}
    assert await saved_form(client, host, draft_id) == {"name": "Friday Cup"}


type EndDraft = Callable[[httpx.AsyncClient, Account, str], Awaitable[None]]


async def discard(client: httpx.AsyncClient, host: Account, draft_id: str) -> None:
    deleted = await client.delete(f"/event-drafts/{draft_id}", headers=host.headers)
    assert deleted.status_code == 204, deleted.text


async def expire(client: httpx.AsyncClient, host: Account, draft_id: str) -> None:
    await age_draft(draft_id, days=31)
    await sweep_once()


async def leave(client: httpx.AsyncClient, host: Account, draft_id: str) -> None:
    deleted = await client.delete("/users/me", headers=host.headers)
    assert deleted.status_code == 204, deleted.text


every_ending = pytest.mark.parametrize(
    "end", [discard, expire, leave], ids=["discarded", "expired", "account deleted"]
)


@every_ending
async def test_a_deleted_drafts_images_go_with_it(
    client: httpx.AsyncClient, storage: FakeSupabase, end: EndDraft
):
    host, other_host = await create_account("host"), await create_account("host")
    other_draft = await start_draft(client, other_host)
    kept = await uploaded(client, other_host, other_draft, "banner")
    draft_id = await start_draft(client, host)
    await uploaded(client, host, draft_id, "banner")
    await uploaded(client, host, draft_id, "header")

    await end(client, host, draft_id)

    assert await draft_ids(client, host) == []
    assert len(storage.files) == 1 and storage.file_at(kept)


@every_ending
async def test_a_draft_is_deleted_even_if_its_files_cant_be(
    client: httpx.AsyncClient,
    storage: FakeSupabase,
    caplog: pytest.LogCaptureFixture,
    end: EndDraft,
):
    host = await create_account("host")
    draft_id = await start_draft(client, host)
    await uploaded(client, host, draft_id, "banner")
    storage.is_down = True

    await end(client, host, draft_id)

    assert await draft_ids(client, host) == []
    assert f"Failed to remove ['{draft_id}/" in caplog.text


async def test_an_image_is_replaced_even_if_the_old_file_cant_be_deleted(
    client: httpx.AsyncClient, storage: FakeSupabase, caplog: pytest.LogCaptureFixture
):
    host = await create_account("host")
    draft_id = await start_draft(client, host)
    await uploaded(client, host, draft_id, "banner")

    async def storage_goes_down() -> None:
        storage.is_down = True

    storage.before_uploaded = storage_goes_down
    url = await uploaded(client, host, draft_id, "banner")

    assert await saved_form(client, host, draft_id) == {"bannerImg": url}
    assert "Failed to remove" in caplog.text


# ---- during an upload ------------------------------------------------------------------


@every_ending
async def test_a_draft_deleted_during_an_upload_leaves_no_file(
    client: httpx.AsyncClient, storage: FakeSupabase, end: EndDraft
):
    host = await create_account("host")
    draft_id = await start_draft(client, host)
    await uploaded(client, host, draft_id, "banner")
    storage.before_uploaded = lambda: end(client, host, draft_id)

    assert_refused(await upload_image(client, host, draft_id, "banner"), 404, NOT_FOUND)

    assert storage.files == {}


async def test_a_draft_published_during_an_upload_gets_the_new_image(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    host = await create_account("host")
    await set_verified(host)
    form = LISTED_LAN | {"hostProfile": host.profile_public_id}
    draft_id = await start_draft(client, host, **form)
    await uploaded(client, host, draft_id, "banner")
    header = await uploaded(client, host, draft_id, "header")
    storage.before_uploaded = lambda: publish(client, host, draft_id)

    images = json_object(await upload_image(client, host, draft_id, "banner"))

    page = json_object(await client.get(LAN_PAGE))
    assert (page["banner_img"], page["header_img"]) == (images["bannerImg"], header)
    assert images["headerImg"] == header
    assert len(storage.files) == 2
    assert storage.file_at(page["banner_img"]) and storage.file_at(header)


async def test_two_uploads_at_once_leave_one_file(client: httpx.AsyncClient, storage: FakeSupabase):
    host = await create_account("host")
    draft_id = await start_draft(client, host)

    await asyncio.gather(*(uploaded(client, host, draft_id, "banner") for _ in range(2)))

    form = await saved_form(client, host, draft_id)
    assert len(storage.files) == 1 and storage.file_at(form["bannerImg"])


async def test_a_published_events_images_cant_be_changed_through_its_old_draft(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    host = await create_account("host")
    form = LISTED_LAN | {"hostProfile": host.profile_public_id}
    draft_id = await start_draft(client, host, **form)
    banner = await uploaded(client, host, draft_id, "banner")
    await publish(client, host, draft_id)

    assert_refused(await upload_image(client, host, draft_id, "banner"), 404, NOT_FOUND)
    assert_refused(await remove_image(client, host, draft_id, "banner"), 404, NOT_FOUND)

    page = json_object(await client.get(LAN_PAGE))
    assert page["banner_img"] == banner and storage.file_at(banner)
