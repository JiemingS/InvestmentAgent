import asyncio
from contextlib import suppress
import json
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from ..observability import SystemStatus, WorkflowTrace
from .conversations import (
    Conversation, ConversationConflict, ConversationDetail, ConversationMissing, ConversationStore,
    RETIRED_TURN, RenameConversation, SendMessage, Turn, workflow_key,
)
from .models import ApprovalPending, ChatInput, ChatResult, ContextTurn
from .quick_prompt_routes import router as quick_prompt_router


router = APIRouter(prefix="/api/agent")
router.include_router(quick_prompt_router)


def _store(request: Request) -> ConversationStore:
    return request.app.state.conversations


def _invoke(operation, *args):
    try:
        return operation(*args)
    except ConversationMissing as error:
        raise HTTPException(404, str(error)) from error
    except ConversationConflict as error:
        raise HTTPException(409, str(error)) from error


def _context(turns: list[Turn], *, include_synthesis: bool = False) -> list[ContextTurn]:
    remaining = 4800
    selected = []
    for turn in reversed(turns):
        if remaining < len(turn.question):
            break
        remaining -= len(turn.question)
        answer = ""
        if turn.result:
            if turn.result.mode == "direct":
                answer = turn.result.direct_answer or ""
            elif include_synthesis and turn.result.paragraphs:
                answer = "\n".join(paragraph.text for paragraph in turn.result.paragraphs)
            else:
                # Only facts formed by local adapters. Never replay external excerpts,
                # external titles or model interpretations to the tool-enabled model.
                answer = "\n".join(item.text for item in turn.result.sources
                                   if item.kind in ("portfolio", "clock")
                                   or (item.kind == "market" and (item.url or "").startswith(
                                       "https://finance.yahoo.com/quote/")))
        answer = answer[:min(900, remaining)]
        remaining -= len(answer)
        selected.append(ContextTurn(question=turn.question, answer=answer))
    return list(reversed(selected))


CLARIFICATIONS = {
    "symbol": ("Which ticker should I use?", "请问你想查看哪个交易代码？"),
    "range": ("Which date range and day unit should I use?", "请确认时间范围，以及按自然日还是交易日计算。"),
    "event": ("Which economic event should I look up?", "请问你指的是哪个经济事件？"),
    "reference": ("Which earlier item should I use?", "请问你指的是前面的哪一项？"),
}


async def _plan(question, history, prior, model):
    from .ollama import OllamaError
    from .planner import prepare_plan
    from .public_search import SECRET

    if SECRET.search(question):
        raise HTTPException(422, "Remove credentials from the request and try again.")
    try:
        plan, jobs = await prepare_plan(question, history, prior, model)
    except (OllamaError, TimeoutError, ValueError) as error:
        raise HTTPException(503, "The local model could not produce a usable research plan.") from error
    return [{**plan.model_dump(exclude_none=False), "registry_version": 1}], jobs, plan.clarification


def _restore_jobs(turn, model):
    from .normalization import Selection, jobs_for
    from .planner import Plan, compile_plan
    from .research_agents import plan_research

    # Previously saved task IDs must match their checkpoint exactly.
    if turn.normalized:
        if "tasks" in turn.normalized[0]:
            saved = dict(turn.normalized[0])
            legacy = saved.pop("registry_version", None) is None
            return compile_plan(turn.question, Plan.model_validate(saved), model, legacy=legacy)
        return jobs_for(turn.question, [Selection.model_validate(item) for item in turn.normalized], model)
    return plan_research(turn.question, turn.routing)


def _clarify(state, question, code, run_id, emit):
    import re

    now = state.agent_clock()
    text = CLARIFICATIONS[code][bool(re.search(r"[\u3400-\u9fff]", question))]
    trace = _trace(state, run_id, emit)
    status = trace.finish("completed", "clarification_required")
    _end_trace(state, run_id)
    return ChatResult(model="deterministic", started_at=now, completed_at=now, status="complete",
                      mode="direct", direct_answer=text, sections=[], sources=[], activity=[], warnings=[],
                      workflow=status)


def _trace(state, run_id, emit):
    def publish(frame):
        state.agent_runs[run_id] = frame
        if emit:
            emit(frame)
    return WorkflowTrace(run_id, publish)


def _end_trace(state, run_id):
    if frame := state.agent_runs.pop(run_id, None):
        if frame.stage == "finished":
            state.agent_recent.pop(run_id, None)
            state.agent_recent[run_id] = frame
            while len(state.agent_recent) > 6:
                del state.agent_recent[next(iter(state.agent_recent))]


async def _run(request: Request, body: ChatInput, progress=None, *, history=None, attempt=None,
               workflow_progress=None, jobs=None, persistent=False, approval_required=False, decision=None):
    from .research_agents import ResearchContext, run_research_turn

    state = request.app.state
    run_id = attempt or str(uuid4())
    trace = _trace(state, run_id, workflow_progress)
    try:
        if jobs is None:
            _, jobs, clarification = await _plan(body.question,
                [ContextTurn(question=question) for question in body.previous_questions], [], state.agent_model)
            if clarification:
                return _clarify(state, body.question, clarification, run_id, workflow_progress)
        if not jobs:
            trace.finish("failed", "unsupported_route")
            raise HTTPException(422, "No supported LangGraph workflow matched this request.")
        context = ResearchContext(state.database, state.market, state.economic_calendar,
                                  state.financial_research, body.question, state.agent_clock,
                                  polymarket=state.polymarket, news=state.news_index,
                                  portfolio_service=state.portfolio_service,
                                  economic_service=state.economic_service)
        turns = history if history is not None else [ContextTurn(question=question) for question in body.previous_questions]
        result = await run_research_turn(state.agent_workflow, run_id, context, jobs, progress,
                                         model=state.agent_model, history=turns, trace=trace, persistent=persistent,
                                         approval_required=approval_required, decision=decision)
        status = {"unavailable": "failed", "partial": "partial", "complete": "completed"}[result.status]
        result.workflow = trace.finish(status, "evidence_unavailable" if status == "failed" else None)
        return result
    except asyncio.CancelledError:
        trace.finish("interrupted", "request_cancelled")
        raise
    except ApprovalPending:
        trace.finish("interrupted", "approval_required")
        raise
    except HTTPException as error:
        if trace.stage != "finished":
            trace.finish("failed", "planning_unavailable" if error.status_code == 503 else "request_failure")
        raise
    except Exception:
        trace.finish("failed", "request_failure")
        raise
    finally:
        _end_trace(state, run_id)


def _stream(run, *, workflow_events: bool = False):
    async def events():
        queue: asyncio.Queue = asyncio.Queue()

        def progress(activity):
            queue.put_nowait({"type": "activity", "activity": activity.model_dump(mode="json")})

        def workflow_progress(status):
            queue.put_nowait({"type": "workflow", "workflow": status.model_dump(mode="json")})

        async def produce():
            try:
                result = await run(progress, workflow_progress if workflow_events else None)
                queue.put_nowait({"type": "result", "result": result.model_dump(mode="json")})
            except HTTPException as error:
                queue.put_nowait({"type": "error", "message": error.detail})
            except asyncio.CancelledError:
                queue.put_nowait({"type": "error", "message": "Generation was interrupted."})
                raise
            except Exception:
                queue.put_nowait({"type": "error", "message": "The local analysis could not be completed."})

        task = asyncio.create_task(produce())
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=10)
                except TimeoutError:
                    event = {"type": "waiting"}
                yield json.dumps(event, ensure_ascii=False) + "\n"
                if event["type"] in ("result", "error"):
                    break
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    return StreamingResponse(events(), media_type="application/x-ndjson", headers={"Cache-Control": "no-store"})


@router.post("/chat", response_model=ChatResult)
async def chat(request: Request, body: ChatInput, stream: bool = False, events: str | None = None):
    async def run(progress=None, workflow_progress=None):
        return await _run(request, body, progress, workflow_progress=workflow_progress)
    if stream:
        return _stream(run, workflow_events=events == "v1")
    return await run()


@router.get("/status", response_model=SystemStatus)
async def system_status(request: Request, response: Response) -> SystemStatus:
    response.headers["Cache-Control"] = "no-store"
    state = request.app.state
    scheduler = state.background_scheduler
    runtime = await state.agent_model.status()
    return SystemStatus(
        executor="langgraph",
        requests=list(state.agent_runs.values()), recent=list(state.agent_recent.values()),
        runtime=runtime,
        pending_approvals=_store(request).pending_approval_count(),
        background=scheduler.snapshot() if scheduler is not None else [],
    )


@router.post("/conversations", status_code=201)
def create_conversation(request: Request) -> Conversation:
    return _store(request).create()


@router.get("/conversations")
def list_conversations(request: Request) -> list[Conversation]:
    return _store(request).list()


@router.get("/conversations/{conversation_id}")
def get_conversation(request: Request, conversation_id: UUID) -> ConversationDetail:
    return _invoke(_store(request).get, str(conversation_id))


@router.patch("/conversations/{conversation_id}")
def rename_conversation(request: Request, conversation_id: UUID, body: RenameConversation) -> Conversation:
    return _invoke(_store(request).rename, str(conversation_id), body.title)


@router.delete("/conversations/{conversation_id}", status_code=204)
async def delete_conversation(request: Request, conversation_id: UUID) -> Response:
    key = str(conversation_id)
    store = _store(request)
    _invoke(store.delete, key)
    state = request.app.state
    from .workflow import flush_checkpoint_deletions
    await flush_checkpoint_deletions(state.agent_workflow, store)
    return Response(status_code=204)


@router.post("/conversations/{conversation_id}/messages", response_model=ChatResult)
async def send_message(request: Request, conversation_id: UUID, body: SendMessage, stream: bool = False,
                       events: str | None = None):
    async def run(progress=None, workflow_progress=None):
        return await _send_message(request, conversation_id, body, progress, workflow_progress)

    if stream:
        return _stream(run, workflow_events=events == "v1")
    try:
        return await run()
    except HTTPException:
        raise
    except Exception as error:
        raise HTTPException(500, "The local analysis could not be completed.") from error


async def _send_message(request, conversation_id, body, progress, workflow_progress):
    store = _store(request)
    key = str(conversation_id)
    state = request.app.state
    jobs, normalized, clarification, expected_latest = [], None, None, None
    saved = _invoke(store.find_turn, key, str(body.id))
    if saved and saved.retired:
        raise HTTPException(409, RETIRED_TURN)
    if saved and saved.question != body.question:
        raise HTTPException(409, "This message ID already belongs to another question.")
    if saved is None or not saved.workflow_enabled and saved.status != "complete":
        planning_id = workflow_key(key, str(body.id))
        planning = _trace(state, planning_id, workflow_progress)
        try:
            expected_latest, completed = _invoke(store.planning_history, key)
            prior = []
            for old in completed:
                for item in old.normalized or []:
                    prior.extend(item["tasks"] if "tasks" in item else [item])
            normalized, jobs, clarification = await _plan(body.question, _context(completed), prior, state.agent_model)
        except asyncio.CancelledError:
            planning.finish("interrupted", "request_cancelled")
            raise
        except HTTPException:
            planning.finish("failed", "planning_unavailable")
            raise
        finally:
            _end_trace(state, planning_id)
    turn, attempt, previous = _invoke(store.begin, key, body, bool(jobs) or bool(saved and saved.workflow_enabled),
                                      None, normalized, expected_latest)
    if attempt is not None and turn.workflow_enabled:
        jobs = _restore_jobs(turn, state.agent_model)
    history = _context(previous, include_synthesis=True)
    chat_input = ChatInput(question=turn.question, previous_questions=[item.question for item in history])

    if attempt is None:
        if turn.pending_approval:
            raise HTTPException(409, "Workflow is waiting for approval.")
        assert turn.result is not None
        return turn.result
    activity = []

    def capture(event):
        activity.append(event)
        store.activity(attempt, activity)
        if progress:
            progress(event)

    try:
        if clarification:
            result = _clarify(state, turn.question, clarification, workflow_key(key, turn.id), workflow_progress)
        else:
            from .workflow import WorkflowConflict, flush_checkpoint_deletions

            try:
                result = await _run(request, chat_input, capture, history=history,
                                    attempt=workflow_key(key, turn.id), workflow_progress=workflow_progress,
                                    jobs=jobs, persistent=True, approval_required=turn.approval_required,
                                    decision=body.approval)
            except ApprovalPending as error:
                message = "Workflow is waiting for approval."
                store.finish(key, attempt, "interrupted", error=message, pending_approval=error.task_id)
                raise HTTPException(409, message) from error
            except WorkflowConflict as error:
                store.finish(key, attempt, "interrupted", error=str(error), pending_approval=turn.pending_approval)
                raise HTTPException(409, str(error)) from error
    except HTTPException as error:
        if error.status_code == 422:
            store.finish(key, attempt, "failed", error=str(error.detail))
        raise
    except asyncio.CancelledError:
        store.finish(key, attempt, "interrupted", error="Generation was interrupted.")
        raise
    except Exception as error:
        message = "The local analysis could not be completed."
        store.finish(key, attempt, "failed", error=message)
        raise
    store.finish(key, attempt, "failed" if result.status == "unavailable" else "complete",
                 result=result)
    if turn.workflow_enabled and result.status != "unavailable":
        await flush_checkpoint_deletions(request.app.state.agent_workflow, store, workflow_key(key, turn.id))
    return result
