"""Local, checkpointed task execution for the opt-in Agent workflow."""

import asyncio
import logging
import os
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from random import uniform
from time import monotonic, time
from typing import Annotated, Literal, NotRequired, TypedDict

import aiosqlite
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, Send, interrupt
from langsmith import tracing_context
from pydantic import BaseModel, ConfigDict, Field

from .models import ApprovalPending
from ..observability import Status

LOGGER = logging.getLogger(__name__)


class Task(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    handler: str
    depends_on: list[str] = Field(default_factory=list)
    approval_required: bool = False
    seconds: float = Field(default=30, gt=0, le=180)
    attempts: int = Field(default=1, ge=1, le=3)
    search_calls: int = Field(default=0, ge=0, le=12)
    public_query: str | None = Field(default=None, max_length=220)


class Outcome(TypedDict):
    status: Literal["completed", "failed", "skipped"]
    attempts: int
    reason: str | None


def merge_outcomes(left: dict[str, Outcome], right: dict[str, Outcome]) -> dict[str, Outcome]:
    return left | right


def merge_artifacts(left: dict[str, dict], right: dict[str, dict]) -> dict[str, dict]:
    return left | right


class State(TypedDict):
    version: int
    tasks: list[dict]
    deadline: float
    searches_remaining: int
    parallelism: int
    outcomes: Annotated[dict[str, Outcome], merge_outcomes]
    artifacts: Annotated[dict[str, dict], merge_artifacts]
    synthesis_state: dict
    final_result: dict
    approvals: dict[str, bool]
    awaiting: str | None
    ready: list[dict]
    research_enabled: bool
    max_research_rounds: int
    research_round: int
    proposed_followups: list[str]
    followup_accepted: list[str]
    followup_stop: str | None


class Work(TypedDict):
    inputs: NotRequired[dict]
    task: dict
    deadline: float


Handler = Callable[[Task], Awaitable[dict | None]]


class Context(TypedDict):
    handlers: Mapping[str, Handler]
    deadline: NotRequired[float]
    research: NotRequired["ResearchHooks"]


@dataclass(frozen=True)
class ResearchHooks:
    synthesize: Callable[[State], Awaitable[dict | list[str]]]
    followups: Mapping[str, Task]
    finalize: Callable[[State], dict | None]
    on_task: Callable[["TaskProgress"], None] | None = None
    on_supplement: Callable[[Task, int], None] | None = None
    run_task: Callable[[Task, dict], Awaitable[dict | None]] | None = None
    select_followups: Callable[[State, list[Task]], Awaitable[list[str]]] | None = None


@dataclass(frozen=True)
class TaskProgress:
    task: Task
    status: Status
    attempt: int
    duration_ms: int
    error_code: str | None = None
    retry_in_ms: int | None = None


class TemporaryTaskError(RuntimeError):
    """A handler may classify a replay-safe provider failure as transient."""

    def __init__(self, retry_after: float | None = None):
        super().__init__()
        self.retry_after = retry_after


def outcome(status: Literal["completed", "failed", "skipped"], attempts: int = 0,
            reason: str | None = None) -> Outcome:
    return {"status": status, "attempts": attempts, "reason": reason}


def initial_state(tasks: list[Task], *, seconds: float = 150, searches: int = 12,
                  parallelism: int = 4, max_research_rounds: int | None = None) -> State:
    if not 0 < seconds <= 180 or not 0 <= searches <= 12 or not 1 <= parallelism <= 4:
        raise ValueError("Invalid workflow budget.")
    dependencies = {task.id: set(task.depends_on) for task in tasks}
    if len(tasks) > 12 or len(dependencies) != len(tasks):
        raise ValueError("Workflow requires at most 12 uniquely identified tasks.")
    if max_research_rounds is not None and not 0 <= max_research_rounds <= 2:
        raise ValueError("Workflow supports up to two supplemental research rounds.")
    remaining = set(dependencies)
    while remaining:
        ready = {key for key in remaining if dependencies[key] <= dependencies.keys() - remaining}
        if not ready:
            raise ValueError("Workflow dependencies must be known and acyclic.")
        remaining -= ready
    return {
        "version": 1, "tasks": [task.model_dump(mode="json", exclude_none=True) for task in tasks],
        "deadline": time() + seconds, "searches_remaining": searches,
        "parallelism": parallelism, "outcomes": {}, "approvals": {}, "awaiting": None, "ready": [],
        "research_enabled": max_research_rounds is not None, "max_research_rounds": max_research_rounds or 0,
        "research_round": 0, "proposed_followups": [], "followup_accepted": [], "followup_stop": None,
    }


def supervise(state: State, runtime: Runtime[Context] | None = None) -> dict:
    outcomes = dict(state["outcomes"])
    approvals = state["approvals"]
    searches = state["searches_remaining"]
    deadline = (runtime.context or {}).get("deadline", state["deadline"]) if runtime else state["deadline"]
    expired = time() >= deadline
    ready = []
    awaiting = None
    for raw in state["tasks"]:
        task = Task.model_validate(raw)
        if task.id in outcomes:
            continue
        if expired:
            outcomes[task.id] = outcome("skipped", reason="deadline")
            continue
        if any(key not in outcomes for key in task.depends_on):
            continue
        if any(outcomes[key]["status"] != "completed" for key in task.depends_on):
            outcomes[task.id] = outcome("skipped", reason="dependency")
            continue
        reservation = task.search_calls * task.attempts
        if reservation > searches:
            outcomes[task.id] = outcome("skipped", reason="search_budget")
            continue
        if task.approval_required and task.id not in approvals:
            awaiting = awaiting or task.id
            continue
        if approvals.get(task.id) is False:
            outcomes[task.id] = outcome("skipped", reason="approval_denied")
            continue
        if len(ready) < state["parallelism"]:
            ready.append(raw)
            searches -= reservation
    return {
        "outcomes": outcomes, "ready": ready, "deadline": deadline,
        "awaiting": awaiting, "searches_remaining": searches,
    }


def route(state: State):
    if state["ready"]:
        return [Send("execute", {"task": task, "deadline": state["deadline"],
                                 "inputs": {key: state["artifacts"].get(key, {}).get("structured", {})
                                            for key in task.get("depends_on", [])}})
                for task in state["ready"]]
    if state["awaiting"]:
        return "approval"
    if len(state["outcomes"]) < len(state["tasks"]):
        # A skipped prerequisite may follow its dependants in the input plan.
        return "supervisor"
    # Missing on internal checkpoints created by the Phase 1 graph.
    return "synthesis" if state.get("research_enabled") else END


async def synthesize(state: State, runtime: Runtime[Context]) -> dict:
    hooks = runtime.context["research"]
    update = await hooks.synthesize({**state, "deadline": runtime.context.get("deadline", state["deadline"])})
    return {"proposed_followups": update} if isinstance(update, list) else update


async def review_research(state: State, runtime: Runtime[Context]) -> dict:
    hooks = runtime.context["research"]
    existing = {task["id"] for task in state["tasks"]}
    candidates = [hooks.followups[key] for key in dict.fromkeys(state["proposed_followups"])
                  if key in hooks.followups and hooks.followups[key].id not in existing]
    gaps = state.get("synthesis_state", {}).get("evidence_gaps", [])
    stop = "no_reliable_evidence" if gaps else None
    if gaps and state["research_round"] >= state["max_research_rounds"]:
        return {"followup_accepted": [], "followup_stop": "round_limit"}
    if candidates:
        if state["research_round"] >= state["max_research_rounds"] or len(state["tasks"]) >= 12:
            stop = "round_limit"
        elif runtime.context.get("deadline", state["deadline"]) - time() <= 3:
            stop = "deadline"
        else:
            if hooks.select_followups:
                candidates = [task for task in candidates
                              if task.search_calls * task.attempts <= state["searches_remaining"]]
                if not candidates:
                    return {"followup_accepted": [], "followup_stop": "search_budget"}
                selected = set(await hooks.select_followups(
                    {**state, "deadline": runtime.context.get("deadline", state["deadline"])}, candidates))
                candidates = [task for task in candidates if task.id in selected]
                if not candidates:
                    return {"followup_accepted": [], "followup_stop": stop}
            admitted: list[Task] = []
            searches = state["searches_remaining"]
            capacity = min(state["parallelism"], 12 - len(state["tasks"]))
            for task in candidates:
                cost = task.search_calls * task.attempts
                if cost <= searches and task.id not in existing:
                    query = state.get("synthesis_state", {}).get("followup_queries", {}).get(task.id)
                    admitted.append(task.model_copy(update={"public_query": query}) if query else task)
                    existing.add(task.id)
                    searches -= cost
                    if len(admitted) == capacity:
                        break
            if admitted:
                round_number = state["research_round"] + 1
                if hooks.on_supplement:
                    for task in admitted:
                        hooks.on_supplement(task, round_number)
                return {
                    "tasks": [*state["tasks"], *(task.model_dump(mode="json", exclude_none=True) for task in admitted)],
                    "research_round": round_number,
                    "followup_accepted": [task.id for task in admitted], "followup_stop": None,
                }
            stop = "search_budget"
    return {"followup_accepted": [], "followup_stop": stop}


async def finalize(state: State, runtime: Runtime[Context]) -> dict:
    result = runtime.context["research"].finalize(state)
    return {"final_result": result} if result is not None else {}


def approval(state: State) -> dict:
    task_id = state["awaiting"]
    assert task_id is not None
    decision = interrupt({"task_id": task_id, "kind": "approve_task"})
    if type(decision) is not bool:
        raise ValueError("Workflow approval requires a boolean decision.")
    return {"approvals": state["approvals"] | {task_id: decision}}


async def execute(work: Work, runtime: Runtime[Context]) -> dict:
    task = Task.model_validate(work["task"])
    handler = runtime.context["handlers"].get(task.handler)
    hooks = runtime.context.get("research")
    if handler is None and not (hooks and hooks.run_task):
        return {"outcomes": {task.id: outcome("failed", reason="unknown_handler")}}
    attempts = 0
    deadline = min(runtime.context.get("deadline", work["deadline"]), time() + task.seconds)
    artifact = None
    result = outcome("failed", reason="timeout")
    begin = monotonic()

    def publish(status: Status, error: str | None = None, delay_ms: int | None = None):
        if hooks and hooks.on_task:
            hooks.on_task(TaskProgress(task, status, attempts, round((monotonic() - begin) * 1000),
                                       error, delay_ms))

    while attempts < task.attempts and time() < deadline:
        attempts += 1
        publish("running")
        try:
            async with asyncio.timeout(max(0, deadline - time())):
                artifact = (await hooks.run_task(task, work.get("inputs", {}))
                            if hooks and hooks.run_task else await handler(task))
        except (TimeoutError, TemporaryTaskError) as error:
            reason = "timeout" if isinstance(error, TimeoutError) else "temporary_failure"
            result = outcome("failed", attempts, reason)
            backoff = 0.1 * 2 ** (attempts - 1)
            delay = uniform(backoff / 2, backoff)
            if isinstance(error, TemporaryTaskError) and error.retry_after is not None:
                delay = max(delay, error.retry_after)
            if attempts >= task.attempts or time() + delay >= deadline:
                break
            publish("retrying", reason, round(delay * 1000))
            await asyncio.sleep(delay)
        except Exception:
            result = outcome("failed", attempts, "handler_failure")
            break
        else:
            result = outcome("completed", attempts)
            break
    publish(result["status"], result["reason"])
    update = {"outcomes": {task.id: result}}
    if artifact is not None:
        update["artifacts"] = {task.id: artifact}
    return update


def build_graph(checkpointer):
    graph = StateGraph(State, context_schema=Context)
    graph.add_node("supervisor", supervise)
    graph.add_node("approval", approval)
    graph.add_node("execute", execute, input_schema=Work)
    graph.add_node("synthesis", synthesize)
    graph.add_node("review_research", review_research)
    graph.add_node("final_output", finalize)
    graph.add_edge(START, "supervisor")
    graph.add_conditional_edges("supervisor", route, ["execute", "approval", "supervisor", "synthesis", END])
    graph.add_edge("approval", "supervisor")
    graph.add_edge("execute", "supervisor")
    graph.add_edge("synthesis", "review_research")
    graph.add_conditional_edges("review_research",
                                lambda state: "supervisor" if state["followup_accepted"] else "final_output",
                                ["supervisor", "final_output"])
    graph.add_edge("final_output", END)
    return graph.compile(checkpointer=checkpointer)


@contextmanager
def lock_workflow_process(path: Path):
    """Hold an OS-owned lock that is released even on hard process termination."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as lock:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@asynccontextmanager
async def open_workflow(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    async with aiosqlite.connect(path) as connection:
        await connection.execute("PRAGMA secure_delete=ON")
        serializer = JsonPlusSerializer(allowed_msgpack_modules=[])
        saver = AsyncSqliteSaver(connection, serde=serializer)
        await saver.setup()
        yield build_graph(saver)


class WorkflowConflict(ValueError):
    pass


async def run_request_plan(graph, run_id: str, tasks: list[Task], handlers: Mapping[str, Handler],
                           *, seconds: float = 150, research: ResearchHooks | None = None,
                           persistent: bool = False, decision: bool | None = None) -> State:
    config = {"configurable": {"thread_id": run_id}, "recursion_limit": 64}
    context: Context = {"handlers": handlers}
    if research is not None:
        context["research"] = research
    seed = initial_state(tasks, seconds=seconds, max_research_rounds=2 if research is not None else None)
    try:
        with tracing_context(enabled=False):
            graph_input = seed
            if persistent:
                context["deadline"] = seed["deadline"]
                saved = await graph.aget_state(config)
                if saved.values.get("tasks") is not None:
                    original = saved.values.get("tasks", [])[:len(tasks)]
                    if original != seed["tasks"] or saved.values.get("version") != seed["version"]:
                        raise WorkflowConflict("The saved workflow plan is incompatible with this request.")
                    if saved.interrupts:
                        if decision is None:
                            raise ApprovalPending(saved.interrupts[0].value["task_id"])
                        graph_input = Command(resume={saved.interrupts[0].id: decision})
                    else:
                        if decision is not None and decision not in saved.values.get("approvals", {}).values():
                            raise WorkflowConflict("This workflow is not waiting for approval.")
                        if not saved.next:
                            return saved.values
                        graph_input = None
                elif decision is not None:
                    raise WorkflowConflict("This workflow is not waiting for approval.")
                elif saved.next:
                    # The input checkpoint can exist before the start task materializes state.
                    graph_input = None
            result = await graph.ainvoke(graph_input, config, context=context, durability="sync")
            if result.get("__interrupt__"):
                raise ApprovalPending(result["__interrupt__"][0].value["task_id"])
            return result
    finally:
        if not persistent:
            await delete_checkpoint(graph, run_id)


async def delete_checkpoint(graph, run_id: str):
    try:
        await graph.checkpointer.adelete_thread(run_id)
    except sqlite3.Error as error:
        LOGGER.warning("Could not clear request checkpoint (%s).", type(error).__name__)


async def flush_checkpoint_deletions(graph, store, run_id: str | None = None):
    keys = [run_id] if run_id is not None else store.checkpoint_deletions()
    for key in keys:
        try:
            await graph.checkpointer.adelete_thread(key)
            store.checkpoint_deleted(key)
        except sqlite3.Error as error:
            LOGGER.warning("Queued workflow cleanup will retry (%s).", type(error).__name__)
