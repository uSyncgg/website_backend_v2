from datetime import datetime
from typing import TypedDict
from xml.etree.ElementTree import Element, SubElement, tostring

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import SitemapCache
from app.models.host_data import (
    LeagueParentEvents,
    ListedEvent,
    WagerEvents,
    XpEvents,
)
from app.services import BASE_URL
from app.services import event_lifecycle as lifecycle
from app.services.event_identity import path_of
from app.services.listed_lans import lan_game, listed_and_hosted_lans
from app.services.listed_leagues import league_page, listed_leagues

EVENT_TYPE_LOOKUP: dict[str, type[ListedEvent]] = {
    "wagers": WagerEvents,
    "head-to-head": XpEvents,
    "league-parents": LeagueParentEvents,
}


class SitemapPage(TypedDict):
    """
    A page to put in the sitemap, as stored.
    """

    path: str
    updated_at: datetime
    game: str


class SitemapUrl(TypedDict):
    """
    One <url> in the sitemap.
    """

    loc: str
    lastmod: str


def _format_sitemap_entries(entries: dict[str, list[SitemapPage]]) -> list[SitemapUrl]:
    """
    Helper function to format sitemap entires appropriately.

    ::param entries the dictionary containing all sitemap entries

    ::return an formatted list dictionaries
    """

    sitemap_entries: list[SitemapUrl] = []

    for table, table_entries in entries.items():
        for entry in table_entries:
            if table != "lans":
                loc = f"{BASE_URL}/games/{entry['game']}{entry['path']}"
            else:
                loc = f"{BASE_URL}/lans{entry['path']}"

            sitemap_entries.append({"loc": loc, "lastmod": entry["updated_at"].isoformat()})

    return sitemap_entries


async def _fetch_sitemap_entries(db: AsyncSession, event: str) -> list[SitemapPage]:
    """
    Asynchronous helper function to fetch all sitemap entries based on event. Past Events stay, as they
    keep bringing in search traffic; Cancelled ones go. Of hosted events, only LANs have a page on
    the site to put here.

    ::param db the Asynchronous database Session
    ::param event the string containing the event

    ::return a list of dictionaries containing all fetched entries
    """

    if event == "lans":
        lans = await db.scalars(listed_and_hosted_lans().where(~lifecycle.cancelled_clause()))
        return [
            {
                "path": path_of(lan.event),
                "updated_at": lan.event.updated_at,
                "game": lan_game(lan.event),
            }
            for lan in lans
        ]

    if event == "leagues":
        leagues = (await db.scalars(listed_leagues().where(~lifecycle.cancelled_clause()))).all()
        return [
            {
                "path": (league_out := league_page(league)).path,
                "updated_at": league.event.updated_at,
                "game": league_out.game,
            }
            for league in leagues
        ]

    table = EVENT_TYPE_LOOKUP[event]
    result = await db.execute(select(table.path, table.updated_at, table.game))
    return [
        {"path": path, "updated_at": updated_at, "game": game}
        for path, updated_at, game in result.tuples()
    ]


async def _to_sitemap_xml(db: AsyncSession) -> bytes:
    """
    Asynchronous helper function to write all entries to the sitemap and convert it into bytes.

    ::param db the Asynchronous database Session

    ::return the bytes of the generated sitemap
    """

    entries: dict[str, list[SitemapPage]] = {}

    for event in ["leagues", "wagers", "lans", "head-to-head", "league-parents"]:
        entries[event] = await _fetch_sitemap_entries(db, event)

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
