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
from .agents.economic import economic_discovery_plan, economic_plan, economic_report
from .agents.final_output import format_result, validate_draft
from .agents.general import general_plan, general_report
from .agents.market_review import MARKET_QUERY, market_review_plan
from .agents.news import news_plan, news_report
from .agents.polymarket import prediction_plan
from .agents.portfolio import PORTFOLIO_ANALYSIS, PORTFOLIO_CHART, portfolio_plan
from .agents.synthesis import Claim, SynthesisDraft, analyze, assess_evidence, review_direct
from .evidence import EvidenceRegistry
from .models import ChatResult, ContextTurn, Evidence, ToolActivity
from .normalization import explicit_task
from .ollama import Ollama, OllamaError
from .planner import select_followups
from .registry import AGENT_REGISTRY
from .public_search import PRIVATE, PRIVATE_NUMBER, SECRET, public_clauses, query_signature, scoped_query
from .tools import NO_PUBLIC_SEARCH_RESULTS, ToolResult
from .workflow import ResearchHooks, State, Task, TaskProgress, TemporaryTaskError, run_request_plan

# These service-owned public scopes are selectable by the Supervisor. Gap text and ledger data
# stay local and never become search terms.
PUBLIC_GAP_TOPICS = {
    "gap-us-data": "latest US economic data inflation GDP employment Federal Reserve",
    "gap-us-markets": "latest US stock market news treasury yields inflation Federal Reserve",
    "gap-us-outlook": "recent US economic outlook growth inflation monetary policy analysis",
    "gap-us-policy": "Federal Reserve latest FOMC statement federal funds target range monetary policy",
}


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

    gap_options: dict[str, str] = {}
    retry_origins: dict[str, str] = {}

    def add_gap_option(key: str, job: Job, topic: str) -> None:
        planned[key] = job
        supplemental[key] = Task(id=key, handler=key, seconds=job.seconds, search_calls=job.search_calls)
        gap_options[key] = topic

    public_topics = dict(PUBLIC_GAP_TOPICS)
    for index, clause in enumerate(public_clauses(ctx.question)[:2], 1):
        if len(clause) <= 160 and not RESEARCH_BLOCK.search(clause):
            if topic := public_topic(ctx.question, clause):
                public_topics[f"gap-public-{index}"] = topic
    for key, topic in public_topics.items():
        add_gap_option(key, Job("general", "verify_public_sources",
                                lambda ctx, query=topic: general_report(ctx, query),
                                28, search_calls=3, question=topic, public_query=topic), topic)
    for event in ("cpi", "jobs report", "gdp"):
        if not any((job.parameters or {}).get("event") == event and
                   (job.parameters or {}).get("timing", "latest") == "latest" for job in jobs):
            add_gap_option(f"gap-release-{event.replace(' ', '-')}",
                           Job("economic", "get_economic_events",
                               lambda ctx, kind=event: economic_report(ctx, kind, "latest"), 28, search_calls=1),
                           f"Latest official US {event} reading")
    for origin, job in tuple(planned.items()):
        if origin not in supplemental and not job.public_query and not job.dependencies and not job.dependency:
            if job.agent in {"portfolio", "economic"}:
                key = f"gap-retry-{origin}"
                add_gap_option(key, job, f"Retry {job.name} after missing, stale or failed evidence")
                retry_origins[key] = origin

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
        public_gap_recovered = any(
            scope in grouped and planned[scope].agent == "general" and
            any(ctx.evidence[key].excerpt and not ctx.evidence[key].stale for key in grouped[scope])
            for scope in gap_options
        )
        return [*warnings, *(warning for task_id, messages in researched_warnings.items() for warning in messages
                             if (task_id not in recovered or warning != NO_PUBLIC_SEARCH_RESULTS)
                             and (not public_gap_recovered or warning != "No public news search scope was approved."))]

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

    def synthesis_update(followups: list[str], queries: dict[str, str] | None = None,
                         reasons: dict[str, str] | None = None, gaps: list[dict] | None = None) -> dict:
        return {"proposed_followups": followups, "synthesis_state": {
            "claims": [claim.model_dump(mode="json") for claim in claims],
            "snapshot": snapshot, "warnings": warnings.copy(), "direct_answer": direct_answer,
            "followup_queries": queries or {}, "followup_reasons": reasons or {}, "evidence_gaps": gaps or [],
        }}

    async def synthesize(state: State) -> dict:
        nonlocal claims, snapshot, direct_answer
        collect(state)
        restore_synthesis(state)
        trace.phase("synthesis", research_round=state["research_round"])
        available = {scope: planned[scope].public_query or "" for scope in supplemental if scope not in grouped and scope not in gap_options and supplemental[scope].search_calls <= state["searches_remaining"]}
        if state["research_round"] >= state["max_research_rounds"]:
            available = {}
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
        if remaining <= 3:
            warnings.append("The turn deadline left insufficient time for model synthesis.")
            trace.task("synthesis", "synthesis", "failed", error_code="deadline")
            return synthesis_update(missing, gaps=state.get("synthesis_state", {}).get("evidence_gaps"))

        proposed = []
        queries = {}
        reasons = {}
        evidence = registry.snapshot(grouped.values())
        activity_id = len(indexed) + state["research_round"] + 1
        publish(ToolActivity(id=activity_id, tool="synthesize_research", status="running", at=ctx.now()))
        begin = monotonic()
        trace.task("synthesis", "synthesis", "running", tool="synthesize_research",
                   attempt=state["research_round"] + 1, error_code=None, duration_ms=None)
        inputs = (
            model, ctx.question, history, evidence, available, current_warnings(),
            {key: outcome["status"] for key, outcome in state["outcomes"].items()},
        )
        assessment = None
        try:
            with GATEWAY.actor("synthesis"):
                async with asyncio.timeout(min(22, remaining - 2)):
                    assessment = await assess_evidence(model, ctx.question, history, evidence, inputs[-1])
        except (OllamaError, TimeoutError, ValidationError):
            # The synthesis draft can still carry gaps if the separate assessment is unavailable.
            pass
        repaired_schema = False
        draft: SynthesisDraft | None = None
        can_research = state["research_round"] < state["max_research_rounds"] and state["searches_remaining"] > 0
        try:
            async with asyncio.timeout(min(55, state["deadline"] - time() - (10 if assessment and can_research else 1))):
                with GATEWAY.actor("synthesis"):
                    try:
                        draft = await analyze(*inputs, assessment=assessment)
                    except ValidationError as error:
                        repaired_schema = True
                        issues = [{"field": list(item["loc"]), "issue": item["type"]}
                                  for item in error.errors(include_input=False)[:8]]
                        draft = await analyze(*inputs, assessment=assessment, feedback=issues)
                with GATEWAY.actor("final_output"):
                    accepted, feedback = await validate_draft(model, draft, evidence, registry)
        except (OllamaError, TimeoutError, ValidationError) as error:
            warnings.append("Local synthesis was unavailable. The verified evidence is still shown.")
            trace.task("synthesis", "synthesis", "failed", duration_ms=round((monotonic() - begin) * 1000),
                       error_code="timeout" if isinstance(error, TimeoutError) else "synthesis_failure")
            publish(ToolActivity(id=activity_id, tool="synthesize_research",
                                 status="timeout" if isinstance(error, TimeoutError) else "error",
                                 at=ctx.now(), duration_ms=round((monotonic() - begin) * 1000)))
        else:
            proposed_draft = draft
            unresolved = feedback
            for _ in range(0 if repaired_schema else 2):
                if ((assessment or draft.evidence_gaps) and state["research_round"] < state["max_research_rounds"] and
                        state["searches_remaining"] >= 3):
                    break
                if not unresolved or (repair_time := state["deadline"] - time() - 2) <= 3:
                    break
                try:
                    async with asyncio.timeout(min(45, repair_time)):
                        with GATEWAY.actor("synthesis"):
                            proposed_draft = await analyze(*inputs, assessment=assessment,
                                                           previous=proposed_draft, feedback=unresolved)
                        with GATEWAY.actor("final_output"):
                            revised_claims, unresolved = await validate_draft(model, proposed_draft, evidence, registry)
                except (OllamaError, TimeoutError, ValidationError):
                    break
                if revised_claims and (not unresolved or len(revised_claims) > len(accepted)):
                    draft, accepted, feedback = proposed_draft, revised_claims, unresolved
            if feedback:
                warnings.append("Some of the analysis could not be verified against the available evidence.")
            # A gap-only draft must not erase an already validated, cited answer from
            # an earlier round. The latest assessment still controls the final gap notice.
            if any(claim.citations for claim in accepted) or not any(claim.citations for claim in claims):
                snapshot, claims = evidence, accepted
            else:
                warnings.append("The latest synthesis produced no verified claims. The earlier analysis is shown.")
            validation_failed = bool(feedback and not claims)
            trace.task("synthesis", "synthesis", "failed" if validation_failed else "completed",
                       error_code="validation_failure" if validation_failed else None,
                       duration_ms=round((monotonic() - begin) * 1000))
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
                reasons[request.scope_id] = request.reason
            publish(ToolActivity(id=activity_id, tool="synthesize_research",
                                 status="error" if validation_failed else "warning" if feedback else "ok",
                                 at=ctx.now(), duration_ms=round((monotonic() - begin) * 1000),
                                 source_ids=list(dict.fromkeys(key for claim in claims for key in claim.citations))))
        gaps = assessment
        if gaps is None:
            gaps = ([gap.model_dump(mode="json") for gap in draft.evidence_gaps] if draft is not None else
                    state.get("synthesis_state", {}).get("evidence_gaps", []))
        if gaps:
            # Existing scoped searches and the service-owned public catalog are both available
            # to the Supervisor, even when Synthesis supplied no legacy scope IDs.
            used_queries = {
                topic.casefold() for task in state["tasks"]
                if (topic := task.get("public_query") or planned[task["id"]].public_query)
            }
            for scope, base in available.items():
                if scope in proposed:
                    continue
                if not dynamic:
                    proposed.append(scope)
                elif (query := scoped_query(base, base + " official sources")) and query.casefold() not in used_queries:
                    proposed.append(scope)
                    queries[scope] = query
                    used_queries.add(query.casefold())
            used_topics = {
                query_signature(topic)
                for task in state["tasks"]
                if (topic := task.get("public_query") or planned[task["id"]].public_query)
            }
            for scope in gap_options:
                job = planned[scope]
                if job.public_query:
                    signature = query_signature(job.public_query)
                    if signature in used_topics:
                        continue
                    used_topics.add(signature)
                if (origin := retry_origins.get(scope)) and grouped.get(origin) and all(
                    not ctx.evidence[key].stale for key in grouped[origin]
                ):
                    continue
                proposed.append(scope)
        return synthesis_update(list(dict.fromkeys([*missing, *proposed])), queries, reasons, gaps)

    def finalize(state: State) -> dict:
        collect(state)
        restore_synthesis(state)
        trace.phase("formatting")
        trace.task("final_output", "final_output", "running")
        if state["followup_stop"] is not None:
            reason = {"round_limit": "research round limit", "deadline": "turn deadline",
                      "search_budget": "search budget"}.get(state["followup_stop"])
            if reason:
                warnings.append(f"Supplemental research stopped at the {reason}.")
        for gap in state.get("synthesis_state", {}).get("evidence_gaps", []):
            prefix = "仍缺少的关键信息" if re.search(r"[\u3400-\u9fff]", ctx.question) else "Material evidence still missing"
            warnings.append(f"{prefix} · {gap['missing_information']}")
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
        reasons = saved.get("followup_reasons", {})
        options = [{"id": task.id, "agent": planned[task.id].agent,
                    "topic": queries.get(task.id) or gap_options.get(task.id) or planned[task.id].public_query,
                    "gap_reason": reasons.get(task.id)}
                   for task in candidates]
        if not dynamic and not saved.get("evidence_gaps"):
            return [task.id for task in candidates]
        trace.task("supervisor", "supervisor", "running", tool="review_evidence_gaps")
        try:
            async with asyncio.timeout(min(25, state["deadline"] - time() - 3)):
                selected = await select_followups(model, ctx.question, options, saved.get("claims", []),
                                                  saved.get("evidence_gaps", []))
        except (OllamaError, TimeoutError, ValidationError):
            trace.task("supervisor", "supervisor", "failed", error_code="followup_review_failed")
            warnings.append("The local Supervisor could not review supplemental research.")
            return []
        trace.task("supervisor", "supervisor", "completed")
        return selected

    state = await run_request_plan(graph, run_id, tasks, {}, persistent=persistent, decision=decision,
                                   research=ResearchHooks(synthesize, supplemental, finalize, on_task, on_supplement, run_task,
                                                          select_followups=choose_followups))
    return ChatResult.model_validate(state["final_result"])
