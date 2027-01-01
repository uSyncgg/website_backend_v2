import uuid
from collections.abc import Awaitable, Callable

import httpx
import pytest

from tests.support.accounts import (
    Account,
    add_player_profile,
    create_account,
    create_staff,
    set_verified,
)
from tests.support.converting import conversion_form, convert, listed_tournament
from tests.support.event_drafts import LISTED_LAN, draft_of, publish
from tests.support.event_images import (
    BUCKET_URL,
    DEFAULT_BANNER,
    IMAGES,
    LAN_HEADER,
    OTHER_HEADER,
    EventImage,
    both_images,
    not_accepted_images,
    opened,
    picture,
    remove_event_image,
    upload_event_image,
    uploaded,
    uploaded_to_event,
)
from tests.support.fake_openai import FakeOpenAI
from tests.support.fake_supabase import FakeSupabase
from tests.support.hosted_events import add_event_admin, create_event, event_page
from tests.support.information_pages import LAN_PAGE, TOURNAMENT_PAGE
from tests.support.listing_caches import another_server
from tests.support.passes import Lan, create_lan
from tests.support.responses import assert_refused, json_object
from tests.support.whole_events import (
    cached_listings_with,
    cancel,
    delete,
    lan_stage,
    staff_cancel,
    start_lan,
)

# Changing a published event's Banner and Header Images. Who may, and in which stage, is in the
# event permission and stage tables. A Draft Event's images are in test_draft_event_images.

pytestmark = pytest.mark.usefixtures("storage")

NOT_FOUND = "Event not found."
CANCELLED = "This event was cancelled."
# Files listings share, in the bucket but in no event's folder.
SHARED_FOLDER = f"{BUCKET_URL}/Frag%20Fest"


async def lan_with_images(client: httpx.AsyncClient, host: Account) -> Lan:
    """A listed LAN at LAN_PAGE, published with both images."""

    draft_id = await draft_of(client, host, LISTED_LAN)
    for image in IMAGES:
        await uploaded(client, host, draft_id, image)
    await publish(client, host, draft_id)
    return Lan(event_id=uuid.UUID(draft_id), slug="friday-cup")


async def tournament_images(client: httpx.AsyncClient) -> tuple[str, str]:
    page = json_object(await client.get(TOURNAMENT_PAGE))
    return page["banner_img"], page["header_img"]


# ---- uploading and removing --------------------------------------------------------------


async def test_a_listed_events_owner_uploads_replaces_and_removes_its_images(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    host = await create_account("host")
    await set_verified(host)
    event_id = await listed_tournament(client, host)

    await uploaded_to_event(client, host, event_id, "banner")
    banner = await uploaded_to_event(client, host, event_id, "banner", picture(1200, 600))
    header = await uploaded_to_event(client, host, event_id, "header", picture(3840, 1200))

    assert await tournament_images(client) == (banner, header)
    assert opened(storage.file_at(banner)).size == (512, 512)
    assert opened(storage.file_at(header)).size == (1920, 600)
    assert len(storage.files) == 2

    removed = json_object(await remove_event_image(client, host, event_id, "banner"))
    assert removed == {"bannerImg": None, "headerImg": header}
    assert await tournament_images(client) == (DEFAULT_BANNER, header)
    removed = json_object(await remove_event_image(client, host, event_id, "header"))
    assert removed == {"bannerImg": None, "headerImg": None}
    assert await tournament_images(client) == (DEFAULT_BANNER, OTHER_HEADER)
    assert storage.files == {}


async def test_a_hosted_events_images_change_by_either_of_its_ids(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    event = await create_event()

    banner = await uploaded_to_event(client, event.host, event.public_id, "banner")

    assert (await event_page(client, event))["bannerImg"] == banner
    assert storage.file_at(banner)


async def test_an_event_admin_uploads_an_image_to_a_hosted_event(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    event = await create_event()
    admin = await add_event_admin(client, event)

    banner = await uploaded_to_event(client, admin, event.public_id, "banner")

    assert (await event_page(client, event))["bannerImg"] == banner
    assert storage.file_at(banner)


async def test_an_unverified_hosts_header_is_kept_but_not_shown(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)

    header = await uploaded_to_event(client, host, event_id, "header")

    assert await tournament_images(client) == (DEFAULT_BANNER, OTHER_HEADER)
    await set_verified(host)
    assert await tournament_images(client) == (DEFAULT_BANNER, header)


async def test_the_manage_page_has_a_hosted_events_own_images_for_those_who_manage_it(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    event = await create_event()
    managers = [event.host, await add_event_admin(client, event), await create_staff()]
    for manager in managers:
        page = await event_page(client, event, manager)
        assert page["bannerImg"] == DEFAULT_BANNER
        assert page["ownImages"] == {"bannerImg": None, "headerImg": None}

    banner = await uploaded_to_event(client, event.host, event.public_id, "banner")
    header = await uploaded_to_event(client, event.host, event.public_id, "header")

    for manager in managers:
        page = await event_page(client, event, manager)
        assert page["ownImages"] == {"bannerImg": banner, "headerImg": header}
        # Its host isn't verified.
        assert page["headerImg"] == OTHER_HEADER


async def test_visitors_arent_sent_a_header_that_isnt_shown(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    event = await create_event()
    header = await uploaded_to_event(client, event.host, event.public_id, "header")

    for visitor in (None, await create_account("host")):
        page = await event_page(client, event, visitor)
        assert page["ownImages"] is None
        assert header not in str(page)


@both_images
@not_accepted_images
async def test_a_file_that_isnt_an_accepted_image_is_refused(
    client: httpx.AsyncClient,
    storage: FakeSupabase,
    image: EventImage,
    file: bytes,
    status_code: int,
    detail: str,
):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)

    refused = await upload_event_image(client, host, event_id, image, file)

    assert_refused(refused, status_code, detail)
    assert storage.files == {}


@both_images
async def test_a_flagged_image_is_refused_and_the_old_one_stays(
    client: httpx.AsyncClient, storage: FakeSupabase, fake_openai: FakeOpenAI, image: EventImage
):
    host = await create_account("host")
    lan = await lan_with_images(client, host)
    before = dict(storage.files), json_object(await client.get(LAN_PAGE))
    fake_openai.flags_everything = True

    refused = await upload_event_image(client, host, lan.event_id, image)

    assert_refused(refused, 422, "This image is not allowed. Please upload another.")
    assert (storage.files, json_object(await client.get(LAN_PAGE))) == before


async def test_someone_elses_upload_is_refused_before_its_moderated(
    client: httpx.AsyncClient, storage: FakeSupabase, fake_openai: FakeOpenAI
):
    host, other_host = await create_account("host"), await create_account("host")
    lan = await lan_with_images(client, host)
    before = dict(storage.files), fake_openai.moderation_calls

    refused = await upload_event_image(client, other_host, lan.event_id, "banner")

    assert_refused(refused, 404, NOT_FOUND)
    assert (storage.files, fake_openai.moderation_calls) == before


async def test_a_new_image_shows_in_the_cached_listings_right_away(client: httpx.AsyncClient):
    host = await create_account("host")
    await set_verified(host)
    lan = await lan_with_images(client, host)

    async def cached_banner() -> str:
        [listed] = json_object(await client.get("/events/Halo/verified"))["lan_events"]
        url: str = listed["banner_img"]
        return url

    before = await cached_banner()
    banner = await uploaded_to_event(client, host, lan.event_id, "banner")
    assert before != banner
    assert await cached_banner() == banner
    json_object(await remove_event_image(client, host, lan.event_id, "banner"))
    assert await cached_banner() == DEFAULT_BANNER


# ---- images other listings use -----------------------------------------------------------


@both_images
@pytest.mark.parametrize("change", ["replaced", "removed", "deleted"])
async def test_an_image_listings_share_outlives_its_use_on_one_of_them(
    client: httpx.AsyncClient, storage: FakeSupabase, image: EventImage, change: str
):
    owner = await create_account("host")
    shared = f"{SHARED_FOLDER}/{image}.webp"
    storage.files[f"event_images/Frag Fest/{image}.webp"] = picture()
    if image == "banner":
        lan, other = [await create_lan(owner=owner, banner_img=shared) for _ in range(2)]
    else:
        lan, other = [
            await create_lan(owner=owner, header_img=shared, verified=True) for _ in range(2)
        ]

    if change == "replaced":
        await uploaded_to_event(client, owner, lan.event_id, image)
    elif change == "removed":
        json_object(await remove_event_image(client, owner, lan.event_id, image))
    else:
        assert (await delete(client, lan.event_id, await create_staff())).status_code == 204

    assert storage.file_at(shared)
    page = json_object(await client.get(f"/events/lans/{other.slug}/information"))
    assert page[f"{image}_img"] == shared


async def test_changing_one_image_says_what_the_other_is(client: httpx.AsyncClient):
    owner = await create_account("host")
    linked = f"{SHARED_FOLDER}/banner.webp"
    lan = await create_lan(owner=owner, banner_img=linked, header_img=LAN_HEADER)

    images = json_object(await remove_event_image(client, owner, lan.event_id, "header"))

    # uSync's shared header counts as none.
    assert images == {"bannerImg": linked, "headerImg": None}


# ---- when the event goes, or stays -------------------------------------------------------

type End = Callable[[httpx.AsyncClient, Account, Lan], Awaitable[httpx.Response]]


async def cancel_then_delete(client: httpx.AsyncClient, host: Account, lan: Lan) -> httpx.Response:
    json_object(await cancel(client, lan.event_id, host))
    return await delete(client, lan.event_id, host)


async def staff_delete(client: httpx.AsyncClient, host: Account, lan: Lan) -> httpx.Response:
    return await delete(client, lan.event_id, await create_staff())


async def leave(client: httpx.AsyncClient, host: Account) -> httpx.Response:
    return await client.delete("/users/me", headers=host.headers)


async def delete_host_profile(client: httpx.AsyncClient, host: Account) -> httpx.Response:
    await add_player_profile(host)
    return await client.delete("/users/me/profiles/host", headers=host.headers)


async def cancel_then_leave(client: httpx.AsyncClient, host: Account, lan: Lan) -> httpx.Response:
    json_object(await cancel(client, lan.event_id, host))
    return await leave(client, host)


async def cancel_then_delete_profile(
    client: httpx.AsyncClient, host: Account, lan: Lan
) -> httpx.Response:
    json_object(await cancel(client, lan.event_id, host))
    return await delete_host_profile(client, host)


every_ending = pytest.mark.parametrize(
    "end",
    [cancel_then_delete, staff_delete, cancel_then_leave, cancel_then_delete_profile],
    ids=["by its owner", "by staff", "with the account", "with the host profile"],
)


@every_ending
async def test_a_deleted_events_images_go_with_it(
    client: httpx.AsyncClient, storage: FakeSupabase, end: End
):
    host = await create_account("host")
    lan = await lan_with_images(client, host)
    assert len(storage.files) == 2

    assert (await end(client, host, lan)).is_success

    assert (await client.get(LAN_PAGE)).status_code == 404
    assert storage.files == {}


@pytest.mark.parametrize("go", [leave, delete_host_profile], ids=["account", "host profile"])
async def test_an_event_that_goes_with_its_host_leaves_the_cached_listings_right_away(
    client: httpx.AsyncClient, go: Callable[[httpx.AsyncClient, Account], Awaitable[httpx.Response]]
):
    host = await create_account("host")
    await set_verified(host)
    lan = await lan_with_images(client, host)
    everywhere = {"game", "type", "sitemap"}
    assert await cached_listings_with(client, lan) == everywhere
    with another_server():
        json_object(await cancel(client, lan.event_id, host))
    assert await cached_listings_with(client, lan) == everywhere

    assert (await go(client, host)).is_success

    assert await cached_listings_with(client, lan) == set()


async def test_a_hosted_events_images_go_when_its_deleted_by_its_public_id(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    event = await create_event()
    await uploaded_to_event(client, event.host, event.public_id, "banner")
    staff = await create_staff()

    deleted = await client.delete(f"/brackets/{event.public_id}", headers=staff.headers)

    assert deleted.status_code == 204, deleted.text
    assert storage.files == {}


@every_ending
async def test_an_event_is_deleted_even_if_its_files_cant_be(
    client: httpx.AsyncClient,
    storage: FakeSupabase,
    caplog: pytest.LogCaptureFixture,
    end: End,
):
    host = await create_account("host")
    lan = await lan_with_images(client, host)
    storage.is_down = True

    assert (await end(client, host, lan)).is_success

    assert (await client.get(LAN_PAGE)).status_code == 404
    assert f"Failed to remove ['{lan.event_id}/" in caplog.text


async def test_an_image_is_removed_even_if_its_file_cant_be_deleted(
    client: httpx.AsyncClient, storage: FakeSupabase, caplog: pytest.LogCaptureFixture
):
    host = await create_account("host")
    lan = await lan_with_images(client, host)
    storage.is_down = True

    json_object(await remove_event_image(client, host, lan.event_id, "banner"))

    assert json_object(await client.get(LAN_PAGE))["banner_img"] == DEFAULT_BANNER
    assert "Failed to remove" in caplog.text


async def test_a_cancelled_event_keeps_its_images(client: httpx.AsyncClient, storage: FakeSupabase):
    host = await create_account("host")
    await set_verified(host)
    lan = await lan_with_images(client, host)
    before = json_object(await client.get(LAN_PAGE))

    json_object(await cancel(client, lan.event_id, host))

    page = json_object(await client.get(LAN_PAGE))
    assert page["stage"] == "cancelled"
    for image in IMAGES:
        assert page[f"{image}_img"] == before[f"{image}_img"]
        assert storage.file_at(page[f"{image}_img"])


async def test_an_event_left_without_an_owner_keeps_its_images(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    host = await create_account("host")
    lan = await lan_with_images(client, host)
    banner = json_object(await client.get(LAN_PAGE))["banner_img"]
    # Cancelled only once it had started, so it stays when its owner goes.
    await start_lan(lan)
    json_object(await staff_cancel(client, lan.event_id, await create_staff()))

    assert (await leave(client, host)).status_code == 204

    assert json_object(await client.get(LAN_PAGE))["banner_img"] == banner
    assert storage.file_at(banner) and len(storage.files) == 2


# ---- during an upload --------------------------------------------------------------------


@every_ending
async def test_an_event_deleted_during_an_upload_leaves_no_file(
    client: httpx.AsyncClient, storage: FakeSupabase, end: End
):
    host = await create_account("host")
    lan = await lan_with_images(client, host)

    async def finish() -> None:
        assert (await end(client, host, lan)).is_success

    storage.before_uploaded = finish

    assert_refused(await upload_event_image(client, host, lan.event_id, "banner"), 404, NOT_FOUND)

    assert storage.files == {}


async def test_an_event_cancelled_during_an_upload_keeps_its_old_image(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    host = await create_account("host")
    lan = await lan_with_images(client, host)
    before = dict(storage.files), json_object(await client.get(LAN_PAGE))["banner_img"]

    async def call_off() -> None:
        json_object(await cancel(client, lan.event_id, host))

    storage.before_uploaded = call_off

    assert_refused(await upload_event_image(client, host, lan.event_id, "banner"), 409, CANCELLED)

    assert await lan_stage(client, lan) == "cancelled"
    assert (storage.files, json_object(await client.get(LAN_PAGE))["banner_img"]) == before


async def test_a_listed_event_converted_during_an_upload_gets_the_new_image(
    client: httpx.AsyncClient, storage: FakeSupabase
):
    host = await create_account("host")
    event_id = await listed_tournament(client, host)
    await uploaded_to_event(client, host, event_id, "banner")

    async def go_hosted() -> None:
        json_object(await convert(client, event_id, host, conversion_form(host)))

    storage.before_uploaded = go_hosted
    banner = await uploaded_to_event(client, host, event_id, "banner")

    page = json_object(await client.get(TOURNAMENT_PAGE))
    assert (page["hosting"], page["banner_img"]) == ("hosted", banner)
    assert len(storage.files) == 1 and storage.file_at(banner)
