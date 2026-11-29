"""Read explicitly configured public RSS and Atom feeds."""

import asyncio
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from hashlib import sha256
from urllib.parse import urlsplit
from xml.etree import ElementTree

from bs4 import BeautifulSoup
import httpcore

from ..gateway import Classification, Data, GATEWAY, GatewayDenied

from .mcp_research import _identity, public_url
from .models import Article

MAX_FEED_BYTES = 512_000


def parse_feed(raw: bytes, url: str, now: datetime) -> list[Article]:
    xml = raw.decode("utf-8-sig")
    if "<!DOCTYPE" in xml or "<!ENTITY" in xml:
        return []
    root = ElementTree.fromstring(xml)
    channel = root.find("channel")
    publisher = ((channel.findtext("title") if channel is not None else root.findtext("{*}title"))
                 or urlsplit(url).hostname or "RSS")
    entries = channel.findall("item") if channel is not None else root.findall("{*}entry")
    articles = []
    for entry in entries[:30]:
        title = (entry.findtext("{*}title") or "").strip()
        link = next((item.get("href") or item.text for item in entry.findall("{*}link")
                     if item.get("rel", "alternate") == "alternate" and (item.get("href") or item.text)), None)
        if not title or not link or not (article_url := public_url(link.strip())):
            continue
        canonical = _identity(article_url)
        stamp = entry.findtext("{*}published") or entry.findtext("{*}pubDate")
        published = None
        if stamp:
            try:
                published = parsedate_to_datetime(stamp) if "," in stamp or "GMT" in stamp else datetime.fromisoformat(stamp)
                published = published.astimezone(UTC) if published.tzinfo and published <= now else None
            except (ValueError, TypeError, OverflowError):
                pass
        description = entry.findtext("{*}description") or entry.findtext("{*}summary") or ""
        excerpt = BeautifulSoup(description, "html.parser").get_text(" ", strip=True)[:700]
        articles.append(Article(
            id=sha256(canonical.encode()).hexdigest()[:32], title=title[:240], url=canonical,
            publisher=publisher.strip()[:120], published_at=published,
            published_date=published.date() if published else None, retrieved_at=now, evidence=excerpt,
        ))
    return articles


async def read_feeds(urls: list[str], now: datetime) -> tuple[list[Article], bool]:
    async def read(url: str) -> list[Article] | None:
        try:
            target, _, data = await GATEWAY.fetch_public(Data(url, Classification.SERVICE_PARAMETER),
                                                          operation="feed", limit=MAX_FEED_BYTES)
            return parse_feed(data, target, now)
        except (httpcore.NetworkError, httpcore.ProtocolError, httpcore.TimeoutException, OSError, TimeoutError,
                GatewayDenied, UnicodeError, ElementTree.ParseError):
            return None

    results = await asyncio.gather(*(read(url) for url in urls))
    return [article for result in results if result for article in result], any(result is None for result in results)
