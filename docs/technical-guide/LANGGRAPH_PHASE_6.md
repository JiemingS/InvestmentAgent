# Workflow and background status

The existing Agent activity panel shows **Current request** and **Background tasks** separately. The request section identifies the executor, workflow stage, supplemental research round, active agents and tools, elapsed time, and retry or error information. The background section shows scheduler status, last outcome, elapsed time and the next check. Data freshness is expandable for each agent or job. The chat, source links and tool history retain their existing layout.

## Wire contract

- Add `events=v1` to either Agent chat stream with `stream=true` to subscribe to the NDJSON record `{"type":"workflow","workflow":{...}}`. Each record is a complete version-1 request snapshot. Its `origin` is `request`, and its `run_id` identifies one attempt. Terminal `result` and `error` records and the existing `activity` and `waiting` records retain their ordering and format. The default stream does not emit standalone workflow records.
- A completed response includes an optional `workflow` snapshot. Conversation history preserves it with the result. Earlier saved results lack that field and still load. A client disconnect can prevent delivery of the terminal workflow event. The saved turn still records the interruption through the existing conversation status.
- `GET /api/agent/status` returns a version-1 LangGraph snapshot with active requests, recent outcomes, pending approvals, Ollama connectivity, configured models, queue counts, and background jobs. Responses use `Cache-Control: no-store`. The global Agent status panel polls this endpoint on every view and incorporates the browser’s live chat frames.
- Status metadata contains task identifiers, fixed labels and error codes, attempts, timing and cache timestamps. It excludes queries, transcript excerpts, tool arguments, portfolio data and provider response bodies. Existing answer evidence and tool activity continue to use their existing fields.

## Freshness and retries

Cache updates distinguish hits, refreshes, stale records, unavailable data and mixed results for a resource. Timestamps are emitted when the underlying service provides them. A stale source can also report its retry eligibility, independently of the scheduler's next check.

A standalone General search can retry a transient provider failure once within its existing search and time budget. The workflow reports the attempt and delay and respects a valid provider `Retry-After` value when the deadline permits. Policy rejections and invalid payloads do not enter this retry path. Dependent tasks and exhausted budgets can appear as skipped. The scheduler reports its next check after a failed or partial refresh.
