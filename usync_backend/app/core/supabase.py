from supabase import AsyncClient, acreate_client

from app.core.settings import required_setting


async def connect_supabase() -> AsyncClient:
    """With the secret key, so it can reach every bucket and account."""

    return await acreate_client(
        required_setting("SUPABASE_URL"), required_setting("SUPABASE_SECRET_KEY")
    )
