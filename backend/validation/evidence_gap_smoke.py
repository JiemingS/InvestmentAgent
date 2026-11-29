"""Run the Chinese acceptance scenario against a temporary ledger and live providers."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .phase8_smoke import serve


QUESTION = "能根据我的投资记录和最近的美国经济情况，给我一点投资建议吗？"


async def main():
    with TemporaryDirectory(prefix="investment-evidence-gap-") as temp:
        async with serve(Path(temp)) as (_, client):
            reply = await client.post("/api/transactions", json={
                "symbol": "VOO", "side": "BUY", "trade_date": "2025-01-02",
                "quantity": "2", "unit_price": "400", "fees": "0",
            })
            reply.raise_for_status()
            previous_stage = None
            previous_tasks = {}
            general_sources = set()
            async with client.stream("POST", "/api/agent/chat?stream=true&events=v1",
                                     json={"question": QUESTION}, timeout=210) as stream:
                stream.raise_for_status()
                async for line in stream.aiter_lines():
                    if not line:
                        continue
                    event = json.loads(line)
                    if event["type"] == "workflow":
                        frame = event["workflow"]
                        stage = (frame["stage"], frame["research_round"])
                        current = {a["id"]: (a["agent"], a["tool"], a["status"], a["error_code"])
                                   for a in frame["agents"]}
                        changed = {key: value for key, value in current.items() if previous_tasks.get(key) != value}
                        if changed or stage != previous_stage:
                            print(*stage, changed, flush=True)
                        previous_stage, previous_tasks = stage, current
                    elif event["type"] == "activity":
                        activity = event["activity"]
                        print("activity", activity["tool"], activity["status"], activity["source_ids"], flush=True)
                        if activity["tool"] == "verify_public_sources":
                            general_sources.update(activity["source_ids"])
                    elif event["type"] == "result":
                        result = event["result"]
                        print(json.dumps({
                            "rounds": result["workflow"]["research_round"],
                            "sources": [(s["id"], s["kind"], s["title"]) for s in result["sources"]],
                            "paragraphs": result["paragraphs"], "warnings": result["warnings"],
                        }, ensure_ascii=False), flush=True)
                        assert result["workflow"]["research_round"] > 0
                        assert any(a["agent"] == "general" and a["status"] == "completed"
                                   and a["tool"] == "verify_public_sources" for a in result["workflow"]["agents"])
                        assert general_sources, "General returned no evidence"
                        assert general_sources & {source["id"] for source in result["synthesis_input"]}, (
                            "General evidence was absent from the final synthesis snapshot"
                        )
                        assert any(general_sources.intersection(item["citations"]) for item in result["paragraphs"]), (
                            "The final answer did not cite supplemental General evidence"
                        )
                        return
            raise AssertionError("No final result")


if __name__ == "__main__":
    asyncio.run(main())
