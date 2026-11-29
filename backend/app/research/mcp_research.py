import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from ..gateway import Classification, Data, EXA_ENDPOINT, GATEWAY, GatewayDenied, public_query, public_url
from .models import Article

MAX_ARTICLES = 6
SEARCH_EXCERPT_CHARS = 700
FETCH_EXCERPT_CHARS = 1200
ARTICLE_FETCH_CHARS = 48_000


@dataclass(frozen=True)
class FetchedPage:
    url: str
    text: str
    is_partial: bool


class ResearchError(RuntimeError):
    pass


class RetryableResearchError(ResearchError):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def _temporary(error: BaseException) -> bool:
    if isinstance(error, BaseExceptionGroup):
        return bool(error.exceptions) and all(_temporary(child) for child in error.exceptions)
    if isinstance(error, httpx2.HTTPStatusError):
        return error.response.status_code in (429, 500, 502, 503, 504)
    return isinstance(error, (TimeoutError, httpx2.TimeoutException, httpx2.NetworkError))


def _retry_after(error: BaseException) -> float | None:
    if isinstance(error, BaseExceptionGroup):
        return max((value for child in error.exceptions if (value := _retry_after(child)) is not None),
                   default=None)
    if not isinstance(error, httpx2.HTTPStatusError):
        return None
    value = error.response.headers.get("Retry-After")
    if value and re.fullmatch(r"d{1,9}", value):
        return float(value)
    if value:
        try:
            target = parsedate_to_datetime(value)
            return max(0, (target - datetime.now(UTC)).total_seconds()) if target.tzinfo else None
        except (TypeError, ValueError, OverflowError):
            pass
    return 2.0 if error.response.status_code == 429 else None


def _short(value: str, limit: int) -> str:
    return " ".join(value.split())[:limit]


def _identity(url: str) -> str:
    parsed = urlsplit(url)
    kept = [
        (key, val) for key, val in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in ("fbclid", "gclid")
    ]
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(sorted(kept)), ""))


def _publication(value: object, now: datetime) -> tuple[datetime | None, date | None]:
    if not isinstance(value, str):
        return None, None
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            day = date.fromisoformat(value)
            return (None, day) if day <= now.date() else (None, None)
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo and stamp <= now:
            return stamp.astimezone(UTC), stamp.date()
    except ValueError:
        pass
    return None, None


def parse_exa(payload: object, retrieved: datetime, cutoff: datetime | None) -> list[Article]:
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise ResearchError("Exa returned an unrecognized search response.")
    seen = set()
    articles = []
    for row in payload["results"]:
        if not isinstance(row, dict) or not isinstance(row.get("url"), str):
            continue
        url = public_url(row["url"])
        if not url:
            continue
        identity = _identity(url)
        if identity in seen:
            continue
        published_at, published_date = _publication(row.get("publishedDate"), retrieved)
        if cutoff and ((published_at and published_at < cutoff) or (published_date and published_date < cutoff.date())):
            continue
        seen.add(identity)
        highlights = row.get("highlights")
        supporting = " ".join(item for item in highlights if isinstance(item, str)) if isinstance(highlights, list) else ""
        if not supporting:
            supporting = row["text"] if isinstance(row.get("text"), str) else ""
        domain = urlsplit(url).hostname or ""
        title = row["title"] if isinstance(row.get("title"), str) else ""
        publisher = row["publisher"] if isinstance(row.get("publisher"), str) else ""
        articles.append(Article(
            id=sha256(identity.encode()).hexdigest()[:32],
            title=_short(title, 300) or domain, url=url, publisher=_short(publisher, 150) or domain.removeprefix("www."),
            published_at=published_at, published_date=published_date, retrieved_at=retrieved,
            evidence=_short(supporting, SEARCH_EXCERPT_CHARS),
        ))
        if len(articles) == MAX_ARTICLES:
            break
    return articles


@asynccontextmanager
async def _exa_transport(api_key: str | None):
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    async with httpx2.AsyncClient(
        headers=headers, timeout=12, follow_redirects=False, trust_env=False,
        event_hooks={"request": [GATEWAY.validate_exa_request]},
    ) as http:
        async with streamable_http_client(EXA_ENDPOINT, http_client=http) as (read, write):
            yield read, write


def _text(result) -> str:
    return "\n".join(item.text for item in result.content if getattr(item, "type", None) == "text")


class MCPResearch:
    def __init__(self, api_key: str | None = None):
        self.api_key = api_key

    async def search(self, query: str, days: int | None, now: datetime, *, news_only: bool = True) -> list[Article]:
        try:
            query = public_query(query)
        except GatewayDenied as error:
            raise ResearchError(str(error)) from error
        cutoff = now - timedelta(days=days) if days is not None else None
        arguments = {
            "query": query, "numResults": MAX_ARTICLES,
            "enableHighlights": True, "highlightsMaxCharacters": SEARCH_EXCERPT_CHARS,
            "textMaxCharacters": SEARCH_EXCERPT_CHARS,
        }
        if news_only:
            arguments["category"] = "news"
        if cutoff is not None:
            arguments.update(startPublishedDate=cutoff.isoformat(), endPublishedDate=now.isoformat())
        try:
            GATEWAY.validate_exa_tool("web_search_advanced_exa", arguments)
            async with asyncio.timeout(20):
                async with Client(_exa_transport(self.api_key), mode="legacy", read_timeout_seconds=12) as client:
                    result = await client.call_tool("web_search_advanced_exa", arguments)
        except Exception as error:
            if _temporary(error):
                raise RetryableResearchError("Exa MCP is unavailable. Try again later.", _retry_after(error)) from error
            raise ResearchError("Exa MCP is unavailable. Try again later.") from error
        if result.is_error:
            if "rate limit" in _text(result).casefold():
                raise RetryableResearchError("Exa MCP search was rate-limited.", retry_after=2)
            raise ResearchError("Exa MCP could not complete the search.")
        try:
            payload = result.structured_content or json.loads(_text(result))
        except (TypeError, ValueError) as error:
            message = _text(result).casefold()
            if "rate limit" in message or "429" in message:
                raise RetryableResearchError("Exa MCP search was rate-limited.", retry_after=2) from error
            raise ResearchError("Exa MCP returned an unrecognized search response.") from error
        return parse_exa(payload, now, cutoff)

    async def fetch(self, url: str) -> tuple[str, str]:
        page = await self._fetch_page(url, max_length=3500)
        return page.url, _short(page.text, FETCH_EXCERPT_CHARS)

    async def fetch_body(self, url: str) -> FetchedPage:
        return await self._fetch_page(url, max_length=ARTICLE_FETCH_CHARS)

    async def _fetch_page(self, url: str, *, max_length: int) -> FetchedPage:
        try:
            final_url, body, partial = await GATEWAY.article(Data(url, Classification.PROVIDER_REFERENCE), max_length)
        except Exception as error:
            raise ResearchError("The public page was unavailable or restricted automated reading.") from error
        return FetchedPage(final_url, body, partial)
