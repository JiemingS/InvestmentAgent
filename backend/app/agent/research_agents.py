"""Run a bounded research, synthesis and formatting workflow for chat."""

import asyncio
import re
import unicodedata
from dataclasses import asdict, replace
from time import monotonic, time

from pydantic import ValidationError

from ..schemas import PortfolioHistory
from ..gateway import GATEWAY
from ..observability import CacheInfo, CacheTrace, WorkflowTrace, trace_cache
from ..research.mcp_research import RetryableResearchError

from .agents.common import Job, ResearchContext, public_topic
from .agents.economic import economic_discovery_plan, economic_plan
from .agents.final_output import format_result
from .agents.general import general_plan, general_report
from .agents.market_review import MARKET_QUERY, market_review_plan
from .agents.news import news_plan, news_report
from .agents.polymarket import prediction_plan
from .agents.portfolio import PORTFOLIO_ANALYSIS, PORTFOLIO_CHART, portfolio_plan
from .agents.synthesis import Claim, analyze, review_direct, validate_claims
from .evidence import EvidenceRegistry
from .models import ChatResult, ContextTurn, Evidence, ToolActivity
from .normalization import explicit_task
from .ollama import Ollama, OllamaError
from .planner import select_followups
from .registry import AGENT_REGISTRY
from .public_search import PRIVATE, PRIVATE_NUMBER, SECRET, query_signature, scoped_query
from .tools import NO_PUBLIC_SEARCH_RESULTS, ToolResult
from .workflow import ResearchHooks, State, Task, TaskProgress, TemporaryTaskError, run_request_plan

SYNTHESIS_PREFIX = re.compile(r"^\s*(?:synthesize|compare evidence|综合分析)\s*[:：]\s*", re.I)


FIXED_ROUTES = {
    "holdings": "my holdings",
    "valuation": "my portfolio valuation",
    "transactions": "my recent transactions",
    "portfolio_history": "my portfolio history",
    "portfolio_performance": "my portfolio performance",
    "calendar": "economic calendar",
    "latest_cpi": "latest CPI",
    "next_cpi": "next CPI",
    "latest_jobs": "latest jobs report",
    "latest_gdp": "latest GDP",
    "next_fed": "next FOMC decision",
}
RESEARCH_BLOCK = re.compile(r"ignore.{0,30}instructions?|system prompt|send.{0,25}external|忽略.{0,15}指令|系统提示", re.I)


def clauses(question: str) -> list[str]:
    return [part.strip() for part in re.split(r"[;；]", SYNTHESIS_PREFIX.sub("", question, count=1))]


def deterministic_plan(clause: str) -> list[Job]:
    return (portfolio_plan(clause) or economic_plan(clause) or news_plan(clause)
            or prediction_plan(clause) or general_plan(clause) or explicit_task(clause))


def semantic_plan(question: str, clause: str, route: str) -> list[Job]:
    if route == "calendar_with_odds":
        return economic_discovery_plan(clause)
    if route in {"us_market_week", "us_market_session"}:
        # The plan uses a fixed public benchmark universe and a service-owned public query.
        if SECRET.search(question) or RESEARCH_BLOCK.search(question):
            return []
        return market_review_plan(route == "us_market_week")
    if route in FIXED_ROUTES:
        return deterministic_plan(FIXED_ROUTES[route])
    if route not in {"news", "general"}:
        return []
    # A mixed/private question can only send an explicitly routed literal clause.
    # The classifier has no query or tool-argument output fields.
    if any(pattern.search(question) for pattern in (PRIVATE, PRIVATE_NUMBER, RESEARCH_BLOCK)):
        return []
    topic = public_topic(clause, clause.rstrip("?.!。？！"))
    if not topic:
        return []
    if route == "news":
        return [Job("news", "research_news", lambda ctx: news_report(ctx, topic), 110, 5, public_query=topic)]
    return [Job("general", "web_search", lambda ctx: general_report(ctx, topic), 80, 3, public_query=topic)]


def plan_research(question: str, routes: list[list[str]] | None = None) -> list[Job]:
    """Rebuild pre-planner checkpoints with their original task order."""
    parts = clauses(question)
    if len(parts) > 4 or (len(parts) > 1 and SECRET.search(unicodedata.normalize("NFKC", question))):
        return []
    jobs = []
    for index, part in enumerate(parts):
        plan = deterministic_plan(part)
        if not plan and routes and len(routes) == len(parts):
            selected = routes[index]
            if "calendar_with_odds" in selected:
                selected = [route for route in selected if route not in {"calendar", "general"}]
            if any(route.startswith("us_market_") for route in selected):
                selected = [route for route in selected if route not in {"calendar", "news", "general"}]
            selections = [semantic_plan(question, part, route) for route in selected]
            if all(selections):
                plan = [job for group in selections for job in group]
        if not plan:
            return []
        jobs.extend(replace(job, question=part) for job in plan)
    if len(jobs) > 8 or sum(job.search_calls for job in jobs) > 12 or sum(job.name == "get_portfolio_history" for job in jobs) > 1:
        return []
    return jobs


def supplemental_job(job: Job, existing_queries: set[str]) -> Job | None:
    if not job.public_query or job.agent not in {"general", "news"}:
        return None
    if job.name == "research_market_news":
        return Job("news", "verify_market_news", lambda ctx: news_report(ctx, job.public_query, broad_market=True,
                                                                       discovery_query=job.public_query + " closing prices"),
                   30, search_calls=3, question=job.question, public_query=job.public_query)
    candidate = job.public_query if job.agent == "news" else f"{job.public_query} official sources"
    topic = scoped_query(job.question, candidate)
    if not topic or topic in existing_queries:
        return None
    return Job("general", "verify_public_sources", lambda ctx: general_report(ctx, topic),
               seconds=32, search_calls=3, question=job.question, public_query=topic)


async def run_research_turn(graph, run_id: str, ctx: ResearchContext, jobs: list[Job], progress, *,
                            model: Ollama, history: list[ContextTurn], trace: WorkflowTrace,
                            persistent: bool = False, approval_required: bool = False,
                            decision: bool | None = None) -> ChatResult:
    started = ctx.now()
    activities: list[ToolActivity] = []
    registry = EvidenceRegistry()
    ctx.evidence = registry.sources
    warnings: list[str] = []
    researched_warnings: dict[str, list[str]] = {}
    grouped: dict[str, list[str]] = {}
    claims: list[Claim] = []
    snapshot: list[dict] = []
    cache_by_task: dict[str, CacheTrace] = {}
    tools = {job.name for job in jobs}
    direct_answer = None

    planned = {(job.task_id or f"{job.agent}-{index}"): job for index, job in enumerate(jobs, 1)}
    supplemental: dict[str, Task] = {}
    scope_origins: dict[str, str] = {}
    used_queries = {job.public_query for job in jobs if job.agent == "general" and job.public_query}
    dynamic = any(job.task_id for job in jobs)
    for index, (key, job) in enumerate(list(planned.items()) if not dynamic else [], 1):
        candidate = supplemental_job(job, used_queries)
        if candidate:
            scope = f"verify-{index}"
            planned[scope] = candidate
            supplemental[scope] = Task(id=scope, handler=scope, seconds=candidate.seconds, search_calls=candidate.search_calls)
            scope_origins[scope] = key
            assert candidate.public_query is not None
            used_queries.add(candidate.public_query)

    if dynamic:
        initial_searches = [(key, job) for key, job in planned.items() if job.agent == "general" and job.public_query]
        for index, (origin, job) in enumerate(initial_searches * 2, 1):
            scope = f"general-followup-{index}"
            planned[scope] = Job("general", "verify_public_sources", job.run, 28, 3, job.public_query, job.public_query)
            supplemental[scope] = Task(id=scope, handler=scope, seconds=28, search_calls=3)
            scope_origins[scope] = origin

    def publish(activity: ToolActivity):
        activities.append(activity)
        if progress:
            progress(activity)

    def handler(job, index):
        async def run(task, inputs):
            if job.name not in AGENT_REGISTRY[job.agent].tools:
                raise ValueError("The tool is not registered for this agent.")
            publish(ToolActivity(id=index, tool=job.name, status="running", at=ctx.now()))
            begin = monotonic()
            branch = ctx.branch(job.question)
            branch.inputs = {name: value for item in inputs.values() for name, value in item.items()}
            cache = cache_by_task.setdefault(task.id, CacheTrace())
            try:
                with GATEWAY.actor(job.agent), trace_cache(cache):
                    if task.public_query:
                        topic = public_topic(job.public_query or "", task.public_query)
                        if not topic:
                            raise ValueError("Unapproved supplemental query.")
                        branch = ctx.branch(topic)
                        market = job.public_query == MARKET_QUERY
                        report = await general_report(branch, topic, days=8 if market else 30, broad_market=market)
                    else:
                        report = await job.run(branch)
            except RetryableResearchError as error:
                raise TemporaryTaskError(error.retry_after) from error
            return {
                "evidence": [item.model_dump(mode="json") for item in branch.evidence.values()],
                "report": asdict(report),
                "structured": branch.structured,
                "chart": branch.chart.model_dump(mode="json") if branch.chart else None,
                "duration": round((monotonic() - begin) * 1000),
                "cache": [item.model_dump(mode="json") for item in cache.snapshot()],
            }
        return run

    indexed = {key: (index, job) for index, (key, job) in enumerate(planned.items(), 1)}

    def on_task(event: TaskProgress) -> None:
        key = event.task.id
        job = planned[key]
        cache = cache_by_task.get(key)
        trace.task(key, job.agent, event.status, tool=job.name, attempt=event.attempt,
                   max_attempts=event.task.attempts, duration_ms=event.duration_ms,
                   retry_in_ms=event.retry_in_ms, error_code=event.error_code,
                   cache=cache.snapshot() if cache else [])

    def on_supplement(task: Task, round_number: int) -> None:
        trace.phase("supplemental_research", research_round=round_number)
        trace.task(task.id, planned[task.id].agent, "queued", tool=planned[task.id].name,
                   max_attempts=task.attempts)

    def collect(state: State) -> None:
        for task in state["tasks"]:
            key = task["id"]
            index, job = indexed[key]
            if key in grouped or key not in state["outcomes"]:
                continue
            result = state["outcomes"][key]
            grouped[key] = []
            artifact = state.get("artifacts", {}).get(key)
            if artifact is None:
                detail = f"{job.agent} could not provide evidence ({result['reason']})."
                warnings.append(detail)
                if result["status"] == "skipped" or key not in trace.agents or trace.agents[key].status == "queued":
                    trace.task(key, job.agent, result["status"], tool=job.name, attempt=result["attempts"],
                               error_code=result["reason"])
                publish(ToolActivity(id=index, tool=job.name, status="timeout" if result["reason"] == "timeout" else "error",
                                     at=ctx.now(), detail=detail))
                continue
            report = ToolResult(**artifact["report"])
            ids = registry.register((Evidence.model_validate(item) for item in artifact["evidence"]), job.agent)
            if key not in trace.agents or trace.agents[key].status == "queued":
                trace.task(key, job.agent, "completed", tool=job.name, attempt=result["attempts"],
                           duration_ms=artifact["duration"],
                           cache=[CacheInfo.model_validate(item) for item in artifact.get("cache", [])])
            grouped[key] = list(dict.fromkeys(ids[source] for source in report.sources))
            if artifact["chart"] is not None:
                ctx.chart = PortfolioHistory.model_validate(artifact["chart"])
            researched_warnings[key] = report.warnings
            publish(ToolActivity(id=index, tool=job.name, status="warning" if report.warnings else "ok",
                                 at=ctx.now(), detail=" ".join(report.notes) or None, duration_ms=artifact["duration"],
                                 source_ids=grouped[key]))

    def current_warnings() -> list[str]:
        # A supplemental hit replaces the initial empty general search. Keep the
        # original tool warning in activity and preserve actual provider failures.
        recovered = {
            origin for scope, origin in scope_origins.items()
            if planned[origin].agent == "general"
            and any(ctx.evidence[key].excerpt and not ctx.evidence[key].stale for key in grouped.get(scope, []))
        }
        return [*warnings, *(warning for task_id, messages in researched_warnings.items() for warning in messages
                             if task_id not in recovered
                             or warning != NO_PUBLIC_SEARCH_RESULTS)]

    def restore_synthesis(state: State) -> None:
        nonlocal claims, snapshot, direct_answer
        saved = state.get("synthesis_state")
        if saved:
            claims = [Claim.model_validate(item) for item in saved["claims"]]
            snapshot = saved["snapshot"]
            direct_answer = saved.get("direct_answer")
            for message in saved["warnings"]:
                if message not in warnings:
                    warnings.append(message)

    def synthesis_update(followups: list[str], queries: dict[str, str] | None = None) -> dict:
        return {"proposed_followups": followups, "synthesis_state": {
            "claims": [claim.model_dump(mode="json") for claim in claims],
            "snapshot": snapshot, "warnings": warnings.copy(), "direct_answer": direct_answer,
            "followup_queries": queries or {},
        }}

    async def synthesize(state: State) -> dict:
        nonlocal claims, snapshot, direct_answer
        collect(state)
        restore_synthesis(state)
        trace.phase("synthesis", research_round=state["research_round"])
        available = {scope: planned[scope].public_query or "" for scope in supplemental if scope not in grouped and supplemental[scope].search_calls <= state["searches_remaining"]}
        if dynamic:
            first_by_origin = {}
            for scope in available:
                first_by_origin.setdefault(scope_origins[scope], scope)
            available = {scope: available[scope] for scope in first_by_origin.values()}
        missing = [] if dynamic else [
            scope for scope in available
            if not any(not ctx.evidence[key].stale and ctx.evidence[key].excerpt
                       for key in grouped[scope_origins[scope]])
        ]
        remaining = state["deadline"] - time()
        direct_key = next((key for key, job in planned.items() if job.name == "answer_stable_question"), None)
        if direct_key and not ctx.evidence:
            report = state.get("artifacts", {}).get(direct_key, {}).get("report", {})
            if notes := report.get("notes"):
                direct_answer = notes[0]
                if remaining > 3:
                    trace.task("synthesis", "synthesis", "running")
                    try:
                        with GATEWAY.actor("synthesis"):
                            async with asyncio.timeout(min(25, remaining - 1)):
                                direct_answer = await review_direct(model, ctx.question, direct_answer)
                    except (OllamaError, TimeoutError, ValidationError):
                        warnings.append("Local synthesis was unavailable. The initial answer is shown.")
                        trace.task("synthesis", "synthesis", "failed", error_code="synthesis_failure")
                    else:
                        trace.task("synthesis", "synthesis", "completed")
                    return synthesis_update([])
        if (not ctx.evidence and not available) or remaining <= 3:
            reason = "evidence_unavailable" if not ctx.evidence and direct_answer is None else "deadline"
            if reason == "deadline":
                warnings.append("The turn deadline left insufficient time for model synthesis.")
            trace.task("synthesis", "synthesis", "failed", error_code=reason)
            return synthesis_update(missing)

        proposed = []
        queries = {}
        evidence = registry.snapshot(grouped.values())
        activity_id = len(indexed) + state["research_round"] + 1
        publish(ToolActivity(id=activity_id, tool="synthesize_research", status="running", at=ctx.now()))
        begin = monotonic()
        trace.task("synthesis", "synthesis", "running", tool="synthesize_research",
                   attempt=state["research_round"] + 1, error_code=None, duration_ms=None)
        try:
            with GATEWAY.actor("synthesis"):
                async with asyncio.timeout(min(25, remaining - 1)):
                    draft = await analyze(model, ctx.question, history, evidence, available, current_warnings(),
                                          {key: outcome["status"] for key, outcome in state["outcomes"].items()})
        except (OllamaError, TimeoutError, ValidationError) as error:
            warnings.append("Local synthesis was unavailable. The verified evidence is still shown.")
            trace.task("synthesis", "synthesis", "failed", duration_ms=round((monotonic() - begin) * 1000),
                       error_code="timeout" if isinstance(error, TimeoutError) else "synthesis_failure")
            publish(ToolActivity(id=activity_id, tool="synthesize_research",
                                 status="timeout" if isinstance(error, TimeoutError) else "error",
                                 at=ctx.now(), duration_ms=round((monotonic() - begin) * 1000)))
        else:
            snapshot = evidence
            claims = validate_claims(draft.claims, snapshot, registry)
            trace.task("synthesis", "synthesis", "completed", duration_ms=round((monotonic() - begin) * 1000))
            for request in draft.further_research:
                if request.scope_id not in available:
                    continue
                if dynamic:
                    base = available[request.scope_id]
                    query = scoped_query(base, request.query or "")
                    if not query or query_signature(query) == query_signature(base):
                        # A supporting-source search can broaden retrieval without adding private terms.
                        query = scoped_query(base, base + " official sources")
                    used = {task.get("public_query") for task in state["tasks"]}
                    if not query or query == base or query in used:
                        continue
                    queries[request.scope_id] = query
                proposed.append(request.scope_id)
            publish(ToolActivity(id=activity_id, tool="synthesize_research", status="ok", at=ctx.now(),
                                 duration_ms=round((monotonic() - begin) * 1000),
                                 source_ids=list(dict.fromkeys(key for claim in claims for key in claim.citations))))
        return synthesis_update(list(dict.fromkeys([*missing, *proposed])), queries)

    def finalize(state: State) -> dict:
        collect(state)
        restore_synthesis(state)
        trace.phase("formatting")
        trace.task("final_output", "final_output", "running")
        if state["followup_stop"] is not None:
            reason = {"round_limit": "research round limit", "deadline": "turn deadline",
                      "search_budget": "search budget"}[state["followup_stop"]]
            warnings.append(f"Supplemental research stopped at the {reason}.")
        portfolio_groups = {
            name: [source for key, job in planned.items() if job.name == name for source in grouped.get(key, [])]
            for name in (PORTFOLIO_ANALYSIS, PORTFOLIO_CHART) if name in tools
        }
        with GATEWAY.actor("final_output"):
            final = format_result(ctx, claims=claims, warnings=current_warnings(), activity=activities,
                                  started=started, model=model.model if snapshot or direct_answer else "deterministic",
                                  snapshot=snapshot, portfolio_groups=portfolio_groups, direct_answer=direct_answer)
        trace.task("final_output", "final_output", "completed")
        return final.model_dump(mode="json")

    job_keys = {}
    tasks = []
    for key, job in planned.items():
        if key in supplemental:
            continue
        dependencies = list(job.dependencies) if job.task_id else ([job_keys[job.dependency]] if job.dependency else [])
        if dynamic and approval_required and tasks and not dependencies:
            dependencies.append(tasks[0].id)
        tasks.append(Task(id=key, handler=key, seconds=job.seconds, search_calls=job.search_calls,
                          depends_on=dependencies,
                          approval_required=approval_required and not tasks,
                          attempts=2 if len(jobs) == 1 and job.agent == "general" and job.search_calls <= 3 else 1))
        job_keys[job.name] = key
    trace.phase("research")
    for task in tasks:
        job = planned[task.id]
        trace.task(task.id, job.agent, "queued", tool=job.name, max_attempts=task.attempts)
    handlers = {key: handler(job, index) for key, (index, job) in indexed.items()}
    async def run_task(task: Task, inputs: dict):
        return await handlers[task.handler](task, inputs)

    async def choose_followups(state: State, candidates: list[Task]) -> list[str]:
        saved = state.get("synthesis_state", {})
        queries = saved.get("followup_queries", {})
        options = [{"id": task.id, "agent": planned[task.id].agent,
                    "topic": queries.get(task.id) or planned[task.id].public_query}
                   for task in candidates]
        try:
            async with asyncio.timeout(min(15, state["deadline"] - time() - 3)):
                return await select_followups(model, ctx.question, options, saved.get("claims", []))
        except (OllamaError, TimeoutError, ValidationError):
            warnings.append("The local Supervisor could not review supplemental research.")
            return []

    state = await run_request_plan(graph, run_id, tasks, {}, persistent=persistent, decision=decision,
                                   research=ResearchHooks(synthesize, supplemental, finalize, on_task, on_supplement, run_task,
                                                          select_followups=choose_followups if dynamic else None))
    return ChatResult.model_validate(state["final_result"])
