"""Capability and data boundary for external providers."""

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
import ipaddress
import json
from numbers import Integral
import re
import socket
import ssl
import unicodedata
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpcore
from bs4 import BeautifulSoup


class GatewayDenied(ValueError):
    pass


class Classification(StrEnum):
    PUBLIC_USER = "public_user"
    PUBLIC_REWRITE = "public_rewrite"
    SERVICE_PARAMETER = "service_parameter"
    PROVIDER_REFERENCE = "provider_reference"
    PRIVATE_LOCAL = "private_local"
    UNTRUSTED_CONTENT = "untrusted_content"
    CREDENTIAL = "credential"


@dataclass(frozen=True)
class Data:
    value: str
    classification: Classification


class PublicQuery(str):
    def __new__(cls, data: Data):
        if data.classification not in (Classification.PUBLIC_USER, Classification.PUBLIC_REWRITE,
                                       Classification.SERVICE_PARAMETER):
            raise GatewayDenied("Search requires a public query.")
        raw = unicodedata.normalize("NFKC", data.value)
        inspected = _decoded(raw)
        if has_credentials(inspected) or any(
            unicodedata.category(char) in {"Cc", "Cf"} and char not in "\n\r\t" for char in inspected
        ):
            raise GatewayDenied("Search contains sensitive or invalid content.")
        text = " ".join(raw.split())
        checks = [_without_public_dates(" ".join(value.split())) for value in (raw, inspected)]
        if (not 2 <= len(text) <= 160 or not any(char.isalnum() for char in text)
                or any(_PRIVATE.search(value) or _PRIVATE.search(value.replace("_", " ")) for value in checks)):
            raise GatewayDenied("Search requires a public topic without private details.")
        return str.__new__(cls, text)


_SECRET = re.compile(
    r"\b(?:password|passcode|credential\w*|access[ _-]*token|api[ _-]*key|ssn|bearer|"
    r"(?:secret|private)[ _-]*key|seed[ _-]*phrase)\b"
    r"|(?:sk|ghp|gho|xox[baprs])[-_][\w-]{8,}|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"
    r"|\b(?:[A-Za-z0-9_-]{16,}\.){2}[A-Za-z0-9_-]{12,}\b|密码|密钥|令牌",
    re.I,
)
_PRIVATE = re.compile(
    r"https?://|[\w.+-]+@[\w.-]+|(?:\d[ ._-]?){8,}|\b\d{3}-\d{2}-\d{4}\b"
    r"|\b(?:account|routing|tax|customer)\s*(?:number|id|balance|#)\b"
    r"|\b(?:my|our|personal|private)\s+(?:\w+\s+){0,3}"
    r"(?:portfolio|holdings?|positions?|transactions?|trades?|cost basis|average cost|market value|"
    r"allocation|performance|returns?|balances?|shares?|accounts?|address|phone|investment history)\b"
    r"|\b(?:i|we)\s+(?:(?:currently|recently)\s+)?(?:hold|own|bought|sold|paid|invested)\b"
    r"|\b\d{1,6}\s+(?:[\w'-]+\s+){1,4}(?:street|avenue|drive|road|lane|boulevard|court)\b"
    r"|\b\d[\d,]*(?:\.\d+)?\s+(?:shares|units)\b|(?:[$€£]\s*\d|\d\s*(?:美元|元|股|份额))"
    r"|我的|我持有|我买|我卖|账户|账号|持仓|成本价|交易明细",
    re.I,
)


def has_credentials(value: str) -> bool:
    return bool(_SECRET.search(_decoded(value)))


def _decoded(value: str) -> str:
    for _ in range(3):
        value = unquote(value)
    return unicodedata.normalize("NFKC", value)


def _without_public_dates(text: str) -> str:
    def remove(match):
        try:
            date.fromisoformat(match[0])
        except ValueError:
            return match[0]
        return " "

    return re.sub(r"(?<![\w-])(?:19|20)\d{2}-\d{2}-\d{2}(?![\w-])", remove, text)


def public_query(text: str, classification: Classification = Classification.PUBLIC_USER) -> PublicQuery:
    return PublicQuery(Data(text, classification))


def public_url(value: str) -> str | None:
    if len(value) > 2048 or re.search(r"[\s\\\x00-\x1f]", value):
        return None
    try:
        url = urlsplit(value)
        host = (url.hostname or "").lower().rstrip(".").encode("idna").decode("ascii")
        if (url.scheme != "https" or url.username is not None or url.port not in (None, 443)
                or not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host)
                or host.endswith((".local", ".localhost", ".internal", ".home.arpa", ".onion"))
                or not any(char.isalpha() for char in host.rsplit(".", 1)[-1])):
            return None
        return urlunsplit(("https", host, url.path or "/", url.query, ""))
    except (ValueError, UnicodeError):
        return None


def clean_reference(url: str) -> str:
    if not (clean := public_url(url)):
        raise GatewayDenied("Destination must be a public HTTPS URL.")
    parsed = urlsplit(clean)
    path = _decoded(parsed.path)
    if (_SECRET.search(path) or re.search(r"[\x00-\x20\\@]", path)
            or re.search(r"/(?:accounts?|private|admin|credentials?|tokens?)(?:/|$)", path, re.I)
            or re.search(r"\d{3}-\d{2}-\d{4}", path)):
        raise GatewayDenied("Destination path contains sensitive or invalid content.")
    query = [
        (key, value) for key, value in parse_qsl(parsed.query)
        if key.casefold() in {"id", "p", "page", "article", "story", "v", "lang"}
        and re.fullmatch(r"[a-zA-Z0-9._-]{1,40}", value)
        and not (_SECRET.search(value) or _PRIVATE.search(value))
    ]
    return urlunsplit(("https", parsed.netloc, parsed.path, urlencode(query), ""))


GRANTS = {
    "service": {"exa", "page", "calendar", "series", "polymarket", "history", "feed", "yahoo"},
    "portfolio": {"yahoo"},
    "economic": {"calendar", "series", "polymarket"},
    "news": {"exa", "page", "feed"},
    "polymarket": {"polymarket", "history"},
    "general": {"exa", "page"},
    "synthesis": set(),
    "final_output": set(),
}
ACTOR: ContextVar[str] = ContextVar("external_actor", default="service")
USER_AGENT = "PersonalInvestmentAgent/1.0"
EXA_ENDPOINT = "https://mcp.exa.ai/mcp?tools=web_search_advanced_exa"
REDIRECTS = {301, 302, 303, 307, 308}


class PublicNetwork(httpcore.AnyIOBackend):
    """Resolve at connect time and connect to a checked numeric address."""

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        if port != 443 or local_address is not None:
            raise GatewayDenied("Public fetch requires direct HTTPS.")
        async with asyncio.timeout(timeout):
            addresses = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
            ips = list(dict.fromkeys(row[4][0] for row in addresses))
            if not ips or any(
                not (address := ipaddress.ip_address(ip)).is_global or address.is_multicast
                or address.is_reserved or (address.version == 6 and (
                    address.ipv4_mapped is not None or address.sixtofour is not None
                    or address.teredo is not None or address in ipaddress.ip_network("64:ff9b::/96")
                ))
                for ip in ips
            ):
                raise GatewayDenied("Destination resolved outside the public internet.")
            failure = None
            for ip in ips:
                try:
                    return await super().connect_tcp(ip, port, timeout=timeout, socket_options=socket_options)
                except (httpcore.ConnectError, httpcore.ConnectTimeout) as error:
                    failure = error
            raise failure


class ExternalToolGateway:
    @staticmethod
    def local_ollama_origin(url: str) -> str:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "::1")
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment
            or re.search(r"[\s\\\x00-\x1f]", url)
        ):
            raise GatewayDenied("INVESTMENT_OLLAMA_URL must be a loopback HTTP origin.")
        return url.rstrip("/")

    @contextmanager
    def actor(self, name: str):
        token = ACTOR.set(name)
        try:
            yield
        finally:
            ACTOR.reset(token)

    def require(self, operation: str) -> None:
        if operation not in GRANTS.get(ACTOR.get(), set()):
            raise GatewayDenied("This caller lacks the requested external capability.")

    def validate_get(self, operation: str, url: str, params=None) -> None:
        self.require(operation)
        if public_url(url) != url or urlsplit(url).query:
            raise GatewayDenied("Provider destination is invalid.")
        parsed = urlsplit(url)
        host, path = parsed.hostname, parsed.path
        if operation == "calendar":
            valid = not params and (
                (host == "www.federalreserve.gov" and (path == "/monetarypolicy/fomccalendars.htm"
                 or re.fullmatch(r"/newsevents/20\d{2}-[a-z]+\.htm", path)))
                or (host == "www.bea.gov" and path in {"/news/schedule/full", "/news/schedule/next-year"})
                or (host == "www.bls.gov" and path == "/schedule/news_release/bls.ics"))
        elif operation == "series":
            valid = (
                host == "api.bls.gov" and path in {"/publicAPI/v2/timeseries/data/" + key
                                                  for key in ("CUSR0000SA0", "LNS14000000")} and not params
            ) or (host == "fred.stlouisfed.org" and path == "/graph/fredgraph.csv" and params
                  and set(params) == {"id", "cosd", "coed"}
                  and params["id"] in {"PCEPI", "GDPC1", "DFEDTARL,DFEDTARU"}
                  and all(re.fullmatch(r"\d{4}-\d{2}-\d{2}", params[key]) for key in ("cosd", "coed")))
        elif operation == "polymarket":
            valid = (host == "gamma-api.polymarket.com" and path == "/public-search" and params
                     and set(params) <= {"q", "limit_per_type", "events_status", "search_profiles", "search_tags"}
                     and isinstance(params.get("q"), PublicQuery) and params.get("limit_per_type") == 15
                     and params.get("search_profiles") == params.get("search_tags") == "false"
                     and params.get("events_status") in (None, "active"))
        elif operation == "history":
            valid = (host == "clob.polymarket.com" and path == "/prices-history" and params
                     and set(params) == {"market", "interval", "fidelity"} and params["interval"] == "1w"
                     and params["fidelity"] == 360 and re.fullmatch(r"[0-9]{1,80}", params["market"]))
        else:
            valid = False
        if not valid:
            raise GatewayDenied("Provider destination or request fields are outside the capability.")

    async def get(self, client, operation: str, url: str, *, params=None):
        self.validate_get(operation, url, params)
        return await client.get(url, params=params, follow_redirects=False)

    async def validate_exa_request(self, request) -> None:
        self.require("exa")
        if str(request.url) != EXA_ENDPOINT or request.method not in {"GET", "POST", "DELETE"}:
            raise GatewayDenied("MCP destination or method is outside the search capability.")
        if request.method == "POST":
            payload = json.loads(await request.aread())
            method = payload.get("method") if isinstance(payload, dict) else None
            if method == "tools/call":
                call = payload.get("params", {})
                if not isinstance(call, dict) or set(call) != {"name", "arguments"}:
                    raise GatewayDenied("MCP tool envelope contains unsupported fields.")
                self.validate_exa_tool(call.get("name"), call.get("arguments"))
            elif method == "tools/list":
                # The MCP SDK checks result schemas with an argument-free listing request.
                if payload.get("params") not in (None, {}):
                    raise GatewayDenied("MCP listing cannot carry caller data.")
            elif method not in {"initialize", "notifications/initialized", "ping"}:
                raise GatewayDenied("MCP method is outside the search capability.")

    def validate_exa_tool(self, name: str, arguments) -> None:
        self.require("exa")
        if name != "web_search_advanced_exa" or not isinstance(arguments, dict):
            raise GatewayDenied("MCP tool is outside the search capability.")
        fixed = {"numResults": 6, "enableHighlights": True, "highlightsMaxCharacters": 700, "textMaxCharacters": 700}
        optional = {"category", "startPublishedDate", "endPublishedDate"}
        if (set(arguments) - ({"query"} | fixed.keys() | optional)
                or any(arguments.get(key) != value for key, value in fixed.items())
                or "query" not in arguments or arguments.get("category") not in (None, "news")
                or any(not isinstance(arguments[key], str) or not re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:\+00:00|Z)", arguments[key]
                ) for key in ("startPublishedDate", "endPublishedDate") if key in arguments)):
            raise GatewayDenied("MCP search fields are outside the capability.")
        if not isinstance(arguments["query"], str) or public_query(arguments["query"]) != arguments["query"]:
            raise GatewayDenied("MCP query must be normalized public text.")

    def yahoo(self, method: str, url: str, symbol: str | None, params: dict) -> None:
        self.require("yahoo")
        if method.upper() != "GET" or not symbol or not public_url(url):
            raise GatewayDenied("Market data request is outside the capability.")
        parsed = urlsplit(url)
        if parsed.query or parsed.fragment:
            raise GatewayDenied("Market data query must use validated fields.")
        if parsed.hostname == "fc.yahoo.com" and parsed.path in ("", "/") and not params:
            return
        if parsed.hostname in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
            if parsed.path == "/v1/test/getcrumb" and not params:
                return
            if (unquote(parsed.path) == f"/v8/finance/chart/{symbol}"
                    and set(params) <= {"range", "interval", "period1", "period2", "includePrePost", "events"}
                    and params.get("range") in (None, "1d", "5d")
                    and params.get("interval") == "1d" and params.get("includePrePost", False) is False
                    and params.get("events") in (None, "div,splits,capitalGains")
                    and all(isinstance(params[key], Integral) and not isinstance(params[key], bool)
                            for key in ("period1", "period2") if key in params)):
                return
        raise GatewayDenied("Market data destination or fields are outside the capability.")

    async def _public_get(self, pool, url: str, limit: int):
        destination = clean_reference(url)
        async with pool.stream("GET", destination, headers={
            b"User-Agent": USER_AGENT.encode(), b"Accept-Encoding": b"identity",
        }, extensions={"timeout": {"connect": 5, "read": 7, "write": 5, "pool": 5}}) as response:
            headers = {key.lower(): value for key, value in response.headers}
            chunks = bytearray()
            if response.status == 200:
                if headers.get(b"content-encoding", b"identity").lower() != b"identity":
                    raise GatewayDenied("Unexpected encoded response.")
                async for chunk in response.aiter_stream():
                    chunks.extend(chunk)
                    if len(chunks) > limit:
                        raise GatewayDenied("Public response exceeded its byte budget.")
            return response.status, headers, bytes(chunks)

    async def _allowed_by_robots(self, pool, url: str) -> bool:
        origin = urlsplit(url)
        target = f"https://{origin.netloc}/robots.txt"
        for _ in range(4):
            status, headers, body = await self._public_get(pool, target, 256_000)
            if status in REDIRECTS and b"location" in headers:
                target = clean_reference(urljoin(target, headers[b"location"].decode("ascii")))
            else:
                break
        if status in (404, 410):
            return True
        if status != 200:
            return False
        rules = RobotFileParser()
        rules.parse(body.decode("utf-8", errors="replace").splitlines())
        return rules.can_fetch(USER_AGENT, url)

    async def fetch_public(self, data: Data, *, operation: str, limit: int) -> tuple[str, dict, bytes]:
        self.require(operation)
        if (operation, data.classification) not in {
            ("page", Classification.PROVIDER_REFERENCE), ("feed", Classification.SERVICE_PARAMETER),
        }:
            raise GatewayDenied("The operation requires a reviewed public reference.")
        url = clean_reference(data.value)
        checked: dict[str, bool] = {}
        async with asyncio.timeout(18), httpcore.AsyncConnectionPool(
            network_backend=PublicNetwork(), ssl_context=ssl.create_default_context(), max_connections=4,
        ) as pool:
            for _ in range(4):
                if url not in checked:
                    checked[url] = await self._allowed_by_robots(pool, url)
                if not checked[url]:
                    raise GatewayDenied("Destination did not permit automated retrieval.")
                status, headers, body = await self._public_get(pool, url, limit)
                if status in REDIRECTS and b"location" in headers:
                    url = clean_reference(urljoin(url, headers[b"location"].decode("ascii")))
                    continue
                if status != 200:
                    raise GatewayDenied("The public document could not be retrieved.")
                return url, headers, body
        raise GatewayDenied("Public document exceeded the redirect budget.")

    async def article(self, data: Data, max_length: int) -> tuple[str, str, bool]:
        url, headers, body = await self.fetch_public(data, operation="page", limit=2_000_000)
        if any(directive in headers.get(b"x-robots-tag", b"").lower()
               for directive in (b"nosnippet", b"noarchive", b"noai")):
            raise GatewayDenied("The public document restricts reuse.")
        media = headers.get(b"content-type", b"").split(b";", 1)[0].strip().lower()
        if media == b"text/plain":
            text = body.decode("utf-8", errors="replace").strip()
        elif media in {b"text/html", b"application/xhtml+xml"}:
            soup = BeautifulSoup(body, "html.parser")
            robots = soup.find("meta", attrs={"name": re.compile(r"^robots$", re.I)})
            if robots and any(word in str(robots.get("content", "")).lower() for word in ("nosnippet", "noarchive", "noai")):
                raise GatewayDenied("The public document restricts reuse.")
            for tag in soup(["script", "style", "iframe", "nav", "form", "header", "footer", "aside", "svg", "noscript"]):
                tag.decompose()
            content = soup.find("article") or soup.find("main") or soup.body or soup
            text = "\n\n".join(" ".join(part.split()) for part in content.stripped_strings if part.strip())
        else:
            raise GatewayDenied("Public document is not supported text.")
        if not text:
            raise GatewayDenied("Public document has no readable body.")
        return url, text[:max_length], len(text) > max_length


GATEWAY = ExternalToolGateway()
