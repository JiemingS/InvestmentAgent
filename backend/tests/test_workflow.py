import asyncio
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("langgraph.checkpoint.sqlite.aio")
from langgraph.types import Command

from app.agent.models import ChatResult
from app.agent.workflow import ResearchHooks, Task, TemporaryTaskError, initial_state, open_workflow, run_request_plan
from app.main import create_app


def config(thread_id):
    return {"configurable": {"thread_id": thread_id}, "recursion_limit": 64}


def test_fan_out_dependencies_retry_and_partial_result(tmp_path):
    async def scenario():
        both_started = asyncio.Event()
        started = set()
        retries = []

        async def parallel(task):
            started.add(task.id)
            if len(started) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), 1)

        async def temporary(task):
            retries.append(task.id)
            if len(retries) == 1:
                raise TemporaryTaskError()

        async def permanent(_task):
            raise ValueError("this must stay out of checkpoint state")

        async def blocked(task):
            pytest.fail(f"Unexpected execution of {task.id}")

        tasks = [
            Task(id="left", handler="parallel"),
            Task(id="right", handler="parallel"),
            Task(id="retry", handler="temporary", depends_on=["left", "right"], attempts=2, search_calls=1),
            Task(id="failure", handler="permanent", attempts=3),
            Task(id="dependent", handler="blocked", depends_on=["failure"]),
            Task(id="over_budget", handler="blocked", depends_on=["retry"], search_calls=1),
        ]
        async with open_workflow(tmp_path / "workflow.sqlite3") as graph:
            result = await graph.ainvoke(
                initial_state(tasks, searches=2), config("fanout"),
                context={"handlers": {"parallel": parallel, "temporary": temporary,
                                      "permanent": permanent, "blocked": blocked}},
                durability="sync",
            )
        outcomes = result["outcomes"]
        assert outcomes["left"]["status"] == outcomes["right"]["status"] == "completed"
        assert outcomes["retry"] == {"status": "completed", "attempts": 2, "reason": None}
        assert outcomes["failure"] == {"status": "failed", "attempts": 1, "reason": "handler_failure"}
        assert outcomes["dependent"]["reason"] == "dependency"
        assert outcomes["over_budget"]["reason"] == "search_budget"
        assert result["searches_remaining"] == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("approved", [True, False])
def test_approval_resumes_after_checkpoint_reopen(tmp_path, approved):
    async def scenario():
        database = tmp_path / "workflow.sqlite3"
        calls = []

        async def handler(task):
            calls.append(task.id)

        context = {"handlers": {"record": handler}}
        tasks = [Task(id="prepare", handler="record"),
                 Task(id="gated", handler="record", approval_required=True, depends_on=["prepare"])]
        async with open_workflow(database) as graph:
            paused = await graph.ainvoke(initial_state(tasks), config("resume"), context=context, durability="sync")
            assert paused["__interrupt__"][0].value == {"task_id": "gated", "kind": "approve_task"}
        assert calls == ["prepare"]

        async with open_workflow(database) as graph:
            result = await graph.ainvoke(Command(resume=approved), config("resume"), context=context, durability="sync")
        if approved:
            assert calls == ["prepare", "gated"]
            assert result["outcomes"]["gated"]["status"] == "completed"
        else:
            assert calls == ["prepare"]
            assert result["outcomes"]["gated"]["reason"] == "approval_denied"

    asyncio.run(scenario())


def test_timeout_and_invalid_plan(tmp_path):
    with pytest.raises(ValueError, match="acyclic"):
        initial_state([Task(id="self", handler="never", depends_on=["self"])])

    async def scenario():
        async def slow(_task):
            await asyncio.sleep(10)

        async with open_workflow(tmp_path / "workflow.sqlite3") as graph:
            result = await graph.ainvoke(
                initial_state([Task(id="slow", handler="slow", seconds=0.05, attempts=3)]),
                config("deadline"), context={"handlers": {"slow": slow}},
            )
        assert result["outcomes"]["slow"] == {"status": "failed", "attempts": 1, "reason": "timeout"}

    asyncio.run(scenario())


def test_recovery_replays_only_unfinished_task(tmp_path):
    async def scenario():
        database = tmp_path / "workflow.sqlite3"
        calls = []
        running = asyncio.Event()

        async def before_restart(task):
            calls.append(task.id)
            if task.id == "second":
                running.set()
                await asyncio.Event().wait()

        async def after_restart(task):
            calls.append(task.id)

        tasks = [Task(id="first", handler="work"),
                 Task(id="second", handler="work", depends_on=["first"])]
        async with open_workflow(database) as graph:
            run = asyncio.create_task(graph.ainvoke(
                initial_state(tasks), config("recover"),
                context={"handlers": {"work": before_restart}}, durability="sync",
            ))
            await asyncio.wait_for(running.wait(), timeout=2)
            run.cancel()
            with pytest.raises(asyncio.CancelledError):
                await run
        async with open_workflow(database) as graph:
            result = await graph.ainvoke(
                None, config("recover"), context={"handlers": {"work": after_restart}}, durability="sync",
            )
        assert calls == ["first", "second", "second"]
        assert {key: value["status"] for key, value in result["outcomes"].items()} == {
            "first": "completed", "second": "completed",
        }

    asyncio.run(scenario())


def test_resume_keeps_persisted_parallel_writes(tmp_path):
    async def scenario():
        database = tmp_path / "workflow.sqlite3"
        calls = []
        slow_started = asyncio.Event()

        async def interrupted(task):
            calls.append(task.id)
            if task.id == "slow":
                slow_started.set()
                await asyncio.Event().wait()
            return {"evidence": "original"}

        async def finished(task):
            calls.append(task.id)
            return {"evidence": "resumed"}

        tasks = [Task(id=name, handler="work", search_calls=1) for name in ("fast", "slow")]
        async with open_workflow(database) as graph:
            run = asyncio.create_task(run_request_plan(
                graph, "parallel-resume", tasks, {"work": interrupted}, persistent=True,
            ))
            try:
                async with asyncio.timeout(3):
                    await slow_started.wait()
                    while True:
                        saved = await graph.checkpointer.aget_tuple(config("parallel-resume"))
                        if any(channel == "artifacts" for _, channel, _ in saved.pending_writes):
                            break
                        await asyncio.sleep(0.01)
            finally:
                run.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await run

        async with open_workflow(database) as graph:
            result = await run_request_plan(graph, "parallel-resume", tasks, {"work": finished}, persistent=True)
        assert calls.count("fast") == 1
        assert calls.count("slow") == 2
        assert result["artifacts"] == {"fast": {"evidence": "original"}, "slow": {"evidence": "resumed"}}
        assert result["searches_remaining"] == 10

    asyncio.run(scenario())


@pytest.mark.parametrize(("seconds", "searches", "rounds", "accept", "expected", "limit"), [
    (150, 3, 2, True, ["verify-1", "verify-2"], "round_limit"),
    (150, 1, 2, True, ["verify-1"], "search_budget"),
    (1, 3, 2, True, [], "deadline"),
    (150, 3, 0, True, [], "round_limit"),
    (150, 3, 2, False, [], None),
])
def test_supervisor_owns_supplemental_budgets(tmp_path, seconds, searches, rounds, accept, expected, limit):
    async def scenario():
        calls, finishes = [], []

        async def ready(task):
            calls.append(task.id)

        async def suggest(state):
            return ["unknown", "verify-1", "verify-1", "verify-2", "verify-3"]

        async def select(_state, candidates):
            assert all(task.id.startswith("verify-") for task in candidates)
            return [task.id for task in candidates] if accept else ["unknown"]

        approved = {name: Task(id=name, handler="verify", search_calls=1)
                    for name in ("verify-1", "verify-2", "verify-3")}
        async with open_workflow(tmp_path / "workflow.sqlite3") as graph:
            result = await graph.ainvoke(
                initial_state([], seconds=seconds, searches=searches, max_research_rounds=rounds, parallelism=1),
                config("supplemental"), context={"handlers": {"verify": ready},
                                                "research": ResearchHooks(suggest, approved, finishes.append,
                                                                          select_followups=select)},
                durability="sync",
            )
        assert calls == expected
        assert result["research_round"] == len(expected)
        assert result["searches_remaining"] == searches - len(expected)
        assert result["followup_stop"] == limit
        assert len(finishes) == 1

    asyncio.run(scenario())


def test_workflow_initialization_failure_stops_startup(tmp_path):
    (tmp_path / "workflow.sqlite3").mkdir()
    with pytest.raises(sqlite3.OperationalError), TestClient(create_app(tmp_path / "portfolio.sqlite3")):
        pytest.fail("Startup continued without the workflow database.")
