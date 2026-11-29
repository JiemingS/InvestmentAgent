"""Versioned, payload-free execution and cache telemetry."""

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from threading import Lock
from time import monotonic
from typing import Literal

from pydantic import BaseModel, Field

Status = Literal["idle", "queued", "running", "waiting", "retrying", "completed", "failed", "skipped", "interrupted"]
Stage = Literal["planning", "research", "synthesis", "supplemental_research", "formatting", "finished"]
Executor = Literal["legacy", "langgraph"]
CacheState = Literal["hit", "refreshed", "stale", "unavailable", "mixed"]


class CacheInfo(BaseModel):
    resource: str
    state: CacheState
    data_at: datetime | None = None
    checked_at: datetime | None = None
    expires_at: datetime | None = None
    retry_at: datetime | None = None
    error_code: str | None = None


class AgentActivity(BaseModel):
    id: str
    agent: str
    status: Status
    tool: str | None = None
    attempt: int | None = None
    max_attempts: int | None = None
    duration_ms: int | None = None
    retry_in_ms: int | None = None
    error_code: str | None = None
    cache: list[CacheInfo] = Field(default_factory=list)


class WorkflowStatus(BaseModel):
    version: Literal[1] = 1
    origin: Literal["request"] = "request"
    run_id: str
    executor: Executor
    stage: Stage
    status: Status | Literal["partial"]
    started_at: datetime
    elapsed_ms: int
    research_round: int
    agents: list[AgentActivity]
    error_code: str | None = None
    fallback_reason: str | None = None


class BackgroundJobStatus(BaseModel):
    id: str
    origin: Literal["background"] = "background"
    status: Status
    last_outcome: Literal["completed", "partial", "failed", "interrupted"] | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    next_run_at: datetime | None = None
    elapsed_ms: int | None = None
    error_code: str | None = None
    cache: list[CacheInfo] = Field(default_factory=list)


class ModelRuntime(BaseModel):
    connected: bool
    model: str
    embedding_model: str
    waiting: int
    running: int
    capacity: int


class SystemStatus(BaseModel):
    version: Literal[1] = 1
    executor: Executor
    requests: list[WorkflowStatus] = Field(default_factory=list)
    recent: list[WorkflowStatus] = Field(default_factory=list)
    pending_approvals: int = 0
    runtime: ModelRuntime | None = None
    background: list[BackgroundJobStatus]


class CacheTrace:
    def __init__(self):
        self._items: dict[str, CacheInfo] = {}
        self._lock = Lock()

    def add(self, item: CacheInfo) -> None:
        with self._lock:
            previous = self._items.get(item.resource)
            if previous:
                states = {previous.state, item.state}
                if "stale" in states:
                    state = "stale"
                else:
                    state = item.state if len(states) == 1 else "mixed"
                item = item.model_copy(update={
                    "state": state,
                    "data_at": min(filter(None, (item.data_at, previous.data_at)), default=None),
                    "checked_at": max(filter(None, (item.checked_at, previous.checked_at)), default=None),
                    "expires_at": min(filter(None, (item.expires_at, previous.expires_at)), default=None),
                    "retry_at": min(filter(None, (item.retry_at, previous.retry_at)), default=None),
                    "error_code": item.error_code or previous.error_code,
                })
            self._items[item.resource] = item

    def snapshot(self) -> list[CacheInfo]:
        with self._lock:
            return [self._items[key] for key in sorted(self._items)]


CURRENT_CACHE_TRACE: ContextVar[CacheTrace | None] = ContextVar("cache_trace", default=None)


@contextmanager
def trace_cache(trace: CacheTrace):
    token = CURRENT_CACHE_TRACE.set(trace)
    try:
        yield
    finally:
        CURRENT_CACHE_TRACE.reset(token)


def note_cache(resource: str, state: CacheState, **metadata) -> None:
    if trace := CURRENT_CACHE_TRACE.get():
        trace.add(CacheInfo(resource=resource, state=state, **metadata))


class WorkflowTrace:
    def __init__(self, run_id: str, emit: Callable[[WorkflowStatus], None] | None):
        self.run_id = run_id
        self.emit = emit
        self.stage: Stage = "planning"
        self.status: Status = "running"
        self.round = 0
        self.started = datetime.now(UTC)
        self.tick = monotonic()
        self.agents: dict[str, AgentActivity] = {}
        self.error_code: str | None = None
        self._publish()

    def snapshot(self) -> WorkflowStatus:
        return WorkflowStatus(
            run_id=self.run_id, executor="langgraph", stage=self.stage, status=self.status,
            started_at=self.started, elapsed_ms=round((monotonic() - self.tick) * 1000),
            research_round=self.round, agents=list(self.agents.values()), error_code=self.error_code,
        )

    def _publish(self) -> None:
        if self.emit is not None:
            self.emit(self.snapshot())

    def phase(self, stage: Stage, *, research_round: int | None = None) -> None:
        if self.stage == stage and (research_round is None or self.round == research_round):
            return
        self.stage = stage
        if research_round is not None:
            self.round = research_round
        self._publish()

    def task(self, id: str, agent: str, status: Status, **changes) -> None:
        previous = self.agents.get(id)
        data = previous.model_dump() if previous else {"id": id, "agent": agent}
        updated = AgentActivity(**(data | {"status": status} | changes))
        if updated != previous:
            self.agents[id] = updated
            self._publish()

    def finish(self, status: Literal["completed", "partial", "failed", "interrupted"],
               error_code: str | None = None) -> WorkflowStatus:
        self.stage, self.status, self.error_code = "finished", status, error_code
        for key, agent in self.agents.items():
            if agent.status in {"running", "queued", "retrying", "waiting"}:
                self.agents[key] = agent.model_copy(update={
                    "status": status if status in {"failed", "interrupted"} else "skipped", "retry_in_ms": None,
                })
        snapshot = self.snapshot()
        if self.emit is not None:
            self.emit(snapshot)
        return snapshot
