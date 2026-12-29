"""The caches of public pages that list events, which each of uSync's servers keeps its own of."""

from collections.abc import Iterator
from contextlib import contextmanager

from cachetools import TTLCache

from app.core.dependencies import ListingCaches
from main import app


def listing_caches() -> ListingCaches:
    """This server's, as main.py gives them to a background job."""

    return ListingCaches(app.state.sitemap_cache, app.state.verified_cache)


@contextmanager
def another_server() -> Iterator[None]:
    """Whatever is requested meanwhile is handled by another server, with its own caches."""

    ours = listing_caches()
    app.state.sitemap_cache = TTLCache(maxsize=1, ttl=3600)
    app.state.verified_cache = TTLCache(maxsize=100, ttl=3600)
    try:
        yield
    finally:
        app.state.sitemap_cache, app.state.verified_cache = ours.sitemap, ours.verified
