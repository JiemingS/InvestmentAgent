"""Default-executor smoke test. Run with uv run --locked from backend."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

import httpx

QUESTION = "Synthesize: my holdings; economic calendar"


@asynccontextmanager
async def serve(root: Path):
    with socket.socket() as socket_probe:
        socket_probe.bind(("127.0.0.1", 0))
        port = socket_probe.getsockname()[1]
    env = os.environ.copy()
    env.update(
        INVESTMENT_DB_PATH=str(root / "portfolio.sqlite3"),
        INVESTMENT_RESEARCH_DB_PATH=str(root / "research.sqlite3"),
        INVESTMENT_AGENT_DB_PATH=str(root / "agent.sqlite3"),
        INVESTMENT_BACKGROUND_ENABLED="1",
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
    )
    with (root / "server.log").open("ab") as log:
        child = subprocess.Popen(
            [getattr(sys, "_base_executable", sys.executable), "-s", "-c",
             "import runpy, site, sys; site.addsitedir(sys.argv.pop(1)); "
             "runpy.run_module('uvicorn', run_name='__main__')",
             sysconfig.get_path("purelib"), "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
            env=env, stdout=log, stderr=log, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=150) as client:
            try:
                async with asyncio.timeout(20):
                    while True:
                        if child.poll() is not None:
                            raise RuntimeError((root / "server.log").read_text(encoding="utf-8", errors="replace"))
                        try:
                            status = await client.get("/api/agent/status")
                            status.raise_for_status()
                            assert status.json()["executor"] == "langgraph"
                            assert status.json()["runtime"]["connected"]
                            break
                        except httpx.ConnectError:
                            await asyncio.sleep(0.05)
                yield child, client
            finally:
                if child.poll() is None:
                    child.terminate()
                await asyncio.to_thread(child.wait)


async def conversation(client):
    response = await client.post("/api/agent/conversations")
    response.raise_for_status()
    return "/api/agent/conversations/" + response.json()["id"]


def check_mixed(result):
    assert result["workflow"]["executor"] == "langgraph"
    assert any(agent["agent"] == "synthesis" and agent["status"] == "completed"
               for agent in result["workflow"]["agents"])
    assert {"portfolio", "calendar"} <= {source["kind"] for source in result["sources"]}
    known = {source["id"] for source in result["sources"]}
    cited = {ref for section in result["sections"] for item in section["items"] for ref in item["citations"]}
    assert cited and cited <= known


async def smoke(root):
    async with serve(root) as (child, client):
        transaction = await client.post("/api/transactions", json={
            "symbol": "VOO", "side": "BUY", "trade_date": "2025-01-02", "quantity": "2",
            "unit_price": "400", "fees": "0", "account": "SMOKE_TEST",
        })
        transaction.raise_for_status()
        original = (await client.get("/api/transactions")).json()

        chart = await client.post("/api/agent/chat", json={"question": "Show my portfolio history"})
        chart.raise_for_status()
        assert chart.json()["workflow"]["executor"] == "langgraph"
        points = chart.json()["portfolio_chart"]["points"]
        chart_points = len(points)
        populated_points = sum(point["market_value"] is not None for point in points)
        assert populated_points > 0

        first = await conversation(client)
        message = {"id": str(uuid4()), "question": QUESTION}
        start = monotonic()
        async with client.stream("POST", first + "/messages?stream=true&events=v1", json=message) as stream:
            stream.raise_for_status()
            assert "application/x-ndjson" in stream.headers["content-type"]
            events = [json.loads(line) async for line in stream.aiter_lines()]
        assert {"workflow", "activity", "result"} <= {event["type"] for event in events}
        initial = events[-1]["result"]
        check_mixed(initial)
        stream_ms = round((monotonic() - start) * 1000)

        protected = await conversation(client)
        approval = {"id": str(uuid4()), "question": QUESTION, "approval_required": True}
        response = await client.post(protected + "/messages", json=approval)
        assert response.status_code == 409
        assert (await client.get(protected)).json()["turns"][0]["pending_approval"] == "portfolio-1"
        background = (await client.get("/api/agent/status")).json()["background"]
        assert {job["id"] for job in background} == {"portfolio", "economic"}
        assert all(job["started_at"] for job in background)
        # Stop only the subprocess this test started, while its approval checkpoint is pending.
        child.kill()
        await asyncio.to_thread(child.wait)

    async with serve(root) as (_, client):
        assert (await client.get("/api/transactions")).json() == original
        assert (await client.get(first)).json()["turns"][0]["result"] == initial
        start = monotonic()
        response = await client.post(protected + "/messages", json={**approval, "approval": True})
        response.raise_for_status()
        resumed = response.json()
        check_mixed(resumed)
        assert "get_economic_events" not in {
            activity["tool"] for activity in resumed["activity"] if activity["status"] == "running"
        }
        replay = await client.post(protected + "/messages", json=approval)
        replay.raise_for_status()
        assert replay.json() == resumed
        print(json.dumps({
            "executor_without_override": initial["workflow"]["executor"],
            "stream_ms": stream_ms,
            "sources": len(initial["sources"]),
            "chart_points": chart_points,
            "populated_chart_points": populated_points,
            "background": {job["id"]: {
                "outcome": job["last_outcome"],
                "error_code": job["error_code"],
                "cache_errors": [entry["error_code"] for entry in job["cache"] if entry["error_code"]],
            } for job in background},
            "restart_resume_ms": round((monotonic() - start) * 1000),
            "approval_resumed": True,
            "replay_preserved": True,
            "ledger_preserved": True,
        }), flush=True)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="phase8-default-") as work:
        asyncio.run(smoke(Path(work)))
