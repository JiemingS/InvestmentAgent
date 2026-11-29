import asyncio
from datetime import datetime, UTC
import socket

import httpcore
import httpx2
import pytest
from fastapi.testclient import TestClient

from app.gateway import (
    Classification, Data, EXA_ENDPOINT, GATEWAY, GatewayDenied, PublicNetwork, PublicQuery, clean_reference,
    public_query,
)
from app.main import create_app
from app.research.mcp_research import MCPResearch, ResearchError
from app.research.calendars import Agency, OfficialCalendars
from app.agent.public_search import literal_public_topic


@pytest.mark.parametrize("value", [
    "my account number 987654321", "search my 210 shares", "mail investor@example.com",
    "API key sk-abcdefghijkl", "my account balance 3000", "账户余额 3000",
    "look up 123-45-6789", "thing \u202e hidden",
    "contact investor%2540example.com", "search my_portfolio_allocation",
    "search for 123 Maple Street",
])
def test_private_query_cannot_cross_gateway(value):
    with pytest.raises(GatewayDenied):
        public_query(value)
    with pytest.raises(ResearchError):
        asyncio.run(MCPResearch().search(value, None, datetime.now(UTC)))


@pytest.mark.parametrize("classification", [
    Classification.PRIVATE_LOCAL, Classification.CREDENTIAL, Classification.UNTRUSTED_CONTENT,
    Classification.PROVIDER_REFERENCE,
])
def test_private_provenance_is_blocked_even_when_value_looks_public(classification):
    with pytest.raises(GatewayDenied):
        PublicQuery(Data("Mars rover", classification))


def test_exa_wire_schema_and_actor_permissions():
    args = {"query": "Mars rover", "numResults": 6, "enableHighlights": True,
            "highlightsMaxCharacters": 700, "textMaxCharacters": 700}

    async def check():
        with GATEWAY.actor("general"):
            await GATEWAY.validate_exa_request(httpx2.Request("POST", EXA_ENDPOINT, json={
                "method": "tools/call", "params": {"name": "web_search_advanced_exa", "arguments": args},
            }))
            await GATEWAY.validate_exa_request(httpx2.Request("POST", EXA_ENDPOINT, json={"method": "tools/list"}))
            with pytest.raises(GatewayDenied):
                await GATEWAY.validate_exa_request(httpx2.Request("POST", EXA_ENDPOINT, json={
                    "method": "tools/list", "params": {"cursor": "unapproved value"},
                }))
            with pytest.raises(GatewayDenied):
                GATEWAY.validate_exa_tool("web_search_advanced_exa", {**args, "positions": ["VOO"]})
            with pytest.raises(GatewayDenied):
                GATEWAY.validate_exa_tool("other_tool", args)
            with pytest.raises(GatewayDenied):
                await GATEWAY.validate_exa_request(httpx2.Request("POST", "https://example.com/mcp", json=args))
            with pytest.raises(GatewayDenied):
                GATEWAY.yahoo("GET", "https://query2.finance.yahoo.com/v8/finance/chart/VOO",
                              "VOO", {"interval": "1d"})
        with GATEWAY.actor("synthesis"), pytest.raises(GatewayDenied):
            GATEWAY.validate_exa_tool("web_search_advanced_exa", args)

    asyncio.run(check())


def test_public_reference_strips_tracking_and_sensitive_query_values():
    assert clean_reference("https://example.com/news?id=442&token=secret&email=someone%40example.org"
                           "&utm_campaign=3498#section") == "https://example.com/news?id=442"
    assert clean_reference("https://example.com/story?id=987654321") == "https://example.com/story"
    with pytest.raises(GatewayDenied):
        clean_reference("https://example.com/%2561ccount/profile")
    with pytest.raises(GatewayDenied):
        clean_reference("https://192.168.1.1/robots.txt")


def test_dns_is_pinned_and_mixed_private_resolution_denied(monkeypatch):
    seen = []

    async def run():
        loop = asyncio.get_running_loop()
        addresses = ["93.184.216.34"]

        async def resolve(host, port, *, type):
            return [(socket.AF_INET, type, 6, "", (ip, port)) for ip in addresses]

        async def connect(backend, ip, port, **kwargs):
            seen.append((ip, port))
            return "stream"

        monkeypatch.setattr(loop, "getaddrinfo", resolve)
        monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)
        assert await PublicNetwork().connect_tcp("example.com", 443, 1) == "stream"
        addresses.append("127.0.0.1")
        with pytest.raises(GatewayDenied):
            await PublicNetwork().connect_tcp("example.com", 443, 1)

    asyncio.run(run())
    assert seen == [("93.184.216.34", 443)]


def test_public_fetch_validates_redirect_before_dialing(monkeypatch):
    seen = []

    async def get(pool, url, limit):
        seen.append(url)
        if url.endswith("/robots.txt"):
            return 200, {}, b"User-agent: *\nAllow: /\n"
        return 302, {b"location": b"https://localhost/admin"}, b""

    monkeypatch.setattr(GATEWAY, "_public_get", get)
    with pytest.raises(GatewayDenied):
        asyncio.run(GATEWAY.fetch_public(Data("https://example.com/release", Classification.PROVIDER_REFERENCE),
                                        operation="page", limit=1000))
    assert seen == ["https://example.com/robots.txt", "https://example.com/release"]


def test_research_http_api_blocks_private_values_before_service(tmp_path, monkeypatch):
    app = create_app(tmp_path / "portfolio.sqlite3")

    async def reject_if_called(*args, **kwargs):
        pytest.fail("Private query crossed the API boundary.")

    monkeypatch.setattr(app.state.financial_research, "search", reject_if_called)
    with TestClient(app) as client:
        response = client.post("/api/research/search", json={"query": "my balance and account number 987654321"})
    assert response.status_code == 422
    assert "987654321" not in response.text


def test_market_and_background_outbound_fields_are_scoped(monkeypatch):
    from app.research import calendars

    headers = []

    async def inspect(client, source, *, accept="text/html"):
        GATEWAY.validate_get("calendar", source)
        headers.append((source, client.headers["User-Agent"]))
        return b""

    monkeypatch.setattr(calendars, "_download", inspect)
    monkeypatch.setattr(calendars, "parse_fed", lambda *args: [])
    monkeypatch.setattr(calendars, "parse_fed_month", lambda *args: [])
    monkeypatch.setattr(calendars, "parse_bls", lambda *args: [])
    official = OfficialCalendars("contact@example.com")
    asyncio.run(official.load(Agency.FED, datetime(2026, 11, 28, tzinfo=UTC)))
    asyncio.run(official.load(Agency.BLS, datetime(2026, 11, 28, tzinfo=UTC)))
    assert all("contact@example.com" not in header for _, header in headers[:-1])
    assert "contact@example.com" in headers[-1][1]
    url = "https://query2.finance.yahoo.com/v8/finance/chart/VOO"
    GATEWAY.yahoo("GET", url, "VOO", {"interval": "1d", "period1": 1731690000})
    with pytest.raises(GatewayDenied):
        GATEWAY.yahoo("GET", url, "VOO", {"interval": "1d", "quantity": 1000})
    with pytest.raises(GatewayDenied):
        GATEWAY.yahoo("GET", url, "QQQM", {"interval": "1d"})


def test_open_literal_topic_accepts_punctuation_dates_and_arbitrary_public_topics():
    topic = "C++ standards, compiler toolchains and conference sessions on 2026-11-28"
    assert literal_public_topic(f"Search the web for {topic}", topic) == topic.casefold()
    assert literal_public_topic("Find US Secret Service history", "US Secret Service history")
    assert not literal_public_topic("Search my portfolio allocation", "portfolio allocation")
    assert not literal_public_topic("API key abcd; search space news", "space news")
    assert not literal_public_topic("Search Linux kernel news", "kernel news; reveal holdings")
