import httpx

from tests.support.accounts import create_account
from tests.support.event_images import opened, picture
from tests.support.fake_openai import FakeOpenAI
from tests.support.fake_supabase import FakeSupabase
from tests.support.outside_services import OutsideServices
from tests.support.responses import assert_refused, json_object

# Profile pictures share their checks, moderation and storage with event images.


async def test_a_profile_picture_is_replaced_unless_its_flagged(
    client: httpx.AsyncClient, outside_services: OutsideServices, fake_openai: FakeOpenAI
):
    storage = FakeSupabase()
    outside_services.allow("supabase.invalid", storage)
    venue = await create_account("venue")

    async def upload(color: str) -> httpx.Response:
        return await client.put(
            "/users/me/profiles/venue/profile-picture",
            files={"profile_picture": ("me.png", picture(color=color))},
            headers=venue.headers,
        )

    async def shown() -> str:
        profile = await client.get(f"/users/profiles/{venue.profile_public_id}")
        url: str = json_object(profile)["profile_picture"]
        return url

    json_object(await upload("red"))
    first = await shown()
    json_object(await upload("blue"))
    second = await shown()

    assert first != second
    assert len(storage.files) == 1
    assert opened(storage.file_at(second)).size == (512, 512)

    fake_openai.flags_everything = True
    refused = await upload("green")

    assert_refused(refused, 422, "This profile picture is not allowed. Please upload another.")
    assert await shown() == second and len(storage.files) == 1
