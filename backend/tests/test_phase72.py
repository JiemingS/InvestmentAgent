import asyncio
import json

from app.agent.inference_queue import InferenceQueue, background_inference
from app.agent.models import ContextTurn
from app.agent.planner import prepare_plan
from app.agent.registry import AGENT_REGISTRY
from app.research.article_summary import grounded_news_text


def test_context_and_parameter_overrides_are_passed_to_the_model():
    class Model:
        async def chat(self, messages, *, schema):
            payload = json.loads(messages[1]["content"])
            assert payload["history"] == ["Show VOO", "What about QQQM?"]
            assert payload["previous_tasks"] == previous
            agents = {agent["name"]: agent for agent in payload["agents"]}
            assert agents.keys() == AGENT_REGISTRY.keys()
            assert agents["portfolio"]["limitations"]
            assert any(capability["name"] == "prices" for capability in agents["portfolio"]["capabilities"])
            assert "system_prompt" not in agents["general"]
            assert schema["$defs"]["PlannedTask"]["properties"]["capability"]["enum"] == [
                capability.name for agent in AGENT_REGISTRY.values() for capability in agent.capabilities
                if capability.delegation == "task"
            ]
            assert "private quantity" not in messages[1]["content"]
            if payload["question"] == "Use the last 90 days.":
                symbols, days = ["QQQM"], 90
            else:
                symbols, days = ["QQQM", "VOO"], 30
            return {"content": json.dumps({"general_topic": None, "clarification": None, "tasks": [
                {"id": "prices", "capability": "prices", "symbols": symbols,
                 "days": days, "unit": "calendar_days"},
            ]})}

    previous = [{"capability": "prices", "symbols": ["VOO"], "days": 30, "unit": "calendar_days"},
                {"capability": "prices", "symbols": ["QQQM"], "days": 30, "unit": "calendar_days"}]
    history = [ContextTurn(question="Show VOO", answer="private quantity"),
               ContextTurn(question="What about QQQM?")]
    override, jobs = asyncio.run(prepare_plan("Use the last 90 days.", history, previous, Model()))
    assert [(task.symbols, task.days) for task in override.tasks] == [(["QQQM"], 90)]
    assert jobs[0].parameters["days"] == 90
    assert [job.agent for job in jobs] == ["portfolio"]
    compared, _ = asyncio.run(prepare_plan("Compare both.", history, previous, Model()))
    assert compared.tasks[0].symbols == ["QQQM", "VOO"]


def test_inference_queue_prioritizes_active_users_and_releases_cancellation():
    async def exercise():
        queue = InferenceQueue(1, 2)
        ran = []
        async def task(name):
            async with queue.slot():
                ran.append(name)
        async with queue.slot():
            with background_inference():
                background = asyncio.create_task(task("background"))
            cancelled = asyncio.create_task(task("cancelled"))
            user = asyncio.create_task(task("user"))
            await asyncio.sleep(0)
            cancelled.cancel()
            await asyncio.gather(cancelled, return_exceptions=True)
        await asyncio.gather(background, user)
        assert ran == ["user", "background"]
        assert queue.running == 0
        assert len(queue.samples) == 3
    asyncio.run(exercise())


def test_news_hybrid_preserves_qualification_and_falls_back():
    quote = "The proposed rate cut could depend on later data."
    grounded = "The article reports: " + quote
    assert grounded_news_text(grounded, quote) == grounded
    assert grounded_news_text("The rate will be cut because of the new data.", quote) == quote


def test_unusable_plan_has_explicit_error(tmp_path, monkeypatch):
    import pytest
    from fastapi.testclient import TestClient
    from app.main import create_app

    pytest.importorskip("langgraph.checkpoint.sqlite.aio")
    app = create_app(tmp_path / "portfolio.sqlite3")

    async def unclassified(*args, schema, **kwargs):
        key = "selections" if "selections" in schema["properties"] else "tasks"
        return {"content": json.dumps({key: []})}

    monkeypatch.setattr(app.state.agent_model, "chat", unclassified)
    with TestClient(app) as client:
        response = client.post("/api/agent/chat", json={"question": "Do something unsupported."})
        assert response.status_code == 503
        assert "usable research plan" in response.json()["detail"]
