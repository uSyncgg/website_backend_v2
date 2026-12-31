from datetime import datetime
from typing import TypedDict
from xml.etree.ElementTree import Element, SubElement, tostring

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import SitemapCache
from app.models.host_data import (
    Events,
    LeagueParentEvents,
    ListedEvent,
    WagerEvents,
    XpEvents,
)
from app.services import BASE_URL
from app.services import event_lifecycle as lifecycle
from app.services.event_page_paths import event_page_path
from app.services.listed_leagues import league_page, listed_leagues

EVENT_TYPE_LOOKUP: dict[str, type[ListedEvent]] = {
    "wagers": WagerEvents,
    "head-to-head": XpEvents,
    "league-parents": LeagueParentEvents,
}


class SitemapPage(TypedDict):
    """
    A page to put in the sitemap, by its path on the site.
    """

    path: str
    updated_at: datetime


class SitemapUrl(TypedDict):
    """
    One <url> in the sitemap.
    """

    loc: str
    lastmod: str


def _format_sitemap_entries(pages: list[SitemapPage]) -> list[SitemapUrl]:
    return [
        {"loc": f"{BASE_URL}{page['path']}", "lastmod": page["updated_at"].isoformat()}
        for page in pages
    ]


async def _fetch_sitemap_entries(db: AsyncSession, event: str) -> list[SitemapPage]:
    """
    Asynchronous helper function to fetch all sitemap entries based on event. Past Events stay, as they
    keep bringing in search traffic; Cancelled ones go. Of hosted events, only LANs and tournaments
    have an Event Page to put here.

    ::param db the Asynchronous database Session
    ::param event the string containing the event

    ::return a list of dictionaries containing all fetched entries
    """

    if event == "lans-and-tournaments":
        found = await db.scalars(
            select(Events).where(
                Events.event_type.in_(("lan", "tournament")), ~lifecycle.cancelled_clause()
            )
        )
        return [
            {"path": page_path, "updated_at": listing.updated_at}
            for listing in found
            if (page_path := event_page_path(listing)) is not None
        ]

    if event == "leagues":
        leagues = (await db.scalars(listed_leagues().where(~lifecycle.cancelled_clause()))).all()
        return [
            {
                "path": f"/games/{(league_out := league_page(league)).game}{league_out.path}",
                "updated_at": league.event.updated_at,
            }
            for league in leagues
        ]

    table = EVENT_TYPE_LOOKUP[event]
    result = await db.execute(select(table.path, table.updated_at, table.game))
    return [
        {"path": f"/games/{game}{path}", "updated_at": updated_at}
        for path, updated_at, game in result.tuples()
    ]


async def _to_sitemap_xml(db: AsyncSession) -> bytes:
    """
    Asynchronous helper function to write all entries to the sitemap and convert it into bytes.

    ::param db the Asynchronous database Session

    ::return the bytes of the generated sitemap
    """

    entries: list[SitemapPage] = []

    for event in ["leagues", "wagers", "lans-and-tournaments", "head-to-head", "league-parents"]:
        entries += await _fetch_sitemap_entries(db, event)

    xml_list = _format_sitemap_entries(entries)

    urlset = Element("urlset", xmlns="http://www.sitemaps.org/schemas/sitemap/0.9")

    for entry in xml_list:
        url_el = SubElement(urlset, "url")
        SubElement(url_el, "loc").text = entry["loc"]
        if lastmod := entry.get("lastmod"):
            SubElement(url_el, "lastmod").text = lastmod

    xml: bytes = tostring(urlset, encoding="utf-8", xml_declaration=True)
    return xml


async def get_sitemap_xml(db: AsyncSession, cache: SitemapCache) -> bytes:
    """
    Asynchronous function to fetch the sitemap from the cache or regenerate it if invalidated.

    ::param db the Asynchronous database Session
    ::param cache the TTLCache to lookup and possibly repopulate

    ::return the bytes of the sitemap
    """

    if xml := cache.get("sitemap"):
        return xml

    xml = await _to_sitemap_xml(db)
    cache["sitemap"] = xml
    return xml


async def invalidate_sitemap_cache(cache: SitemapCache) -> None:
    """
    Asynchronous function to invalidate the sitemap from the cache by popping it.

    ::param cache the TTLCache to remove the sitemap from
    """

    cache.pop("sitemap", None)
