# LangGraph Phase 1

This page describes the foundation. See [Phase 2](LANGGRAPH_PHASE_2.md) for the research routes built on it.

The optional workflow wraps the existing Agent as a single task at the chat endpoints. Both JSON and NDJSON responses use the existing result and activity models. Conversation attempts keep their existing lease and deduplication behavior. The legacy task is called once per admitted request. A runtime failure is returned through the existing API error path, so switching executors never repeats an in-flight turn.

The supervisor accepts a validated dependency plan. It dispatches batches of ready tasks with LangGraph `Send` and merges task outcomes by ID. A failed prerequisite skips its dependants. Independent tasks can still complete. The scheduler defaults to four concurrent tasks, a 150-second deadline, and twelve search units. Search units are reserved before dispatch for every permitted attempt. Task handlers are responsible for honoring their declared per-attempt search cost. Retry is available for timeouts and explicit transient failures, with exponential backoff and jitter. Task deadlines bound the entire retry sequence.

The graph uses async SQLite checkpointing, synchronous durability, and strict deserialization. Checkpoints hold the plan, budget, approval decisions, and outcome metadata. The adapter keeps the question, conversation history, and response in the existing local execution path. Graph tracing is disabled for application requests. `workflow.sqlite3` has its own lifecycle, outside business database migrations. The adapter clears temporary checkpoint rows on exit. A hard process stop can leave those rows behind. Internal resumable workflow runs retain their checkpoints.

Internal workflow tasks can pause for approval and resume by re-opening the database and submitting `Command(resume=...)` for the same thread. A stopped workflow can also resume pending work by invoking with no new input and providing its handlers again. Approvals are evaluated within the original deadline. An unfinished handler can run again on recovery, so resumable handlers must be replay-safe. The legacy chat adapter continues to use the existing turn retry behavior. The internal approval and resume primitives have no public chat endpoint in this phase.

Run the backend suite from `backend` on Windows with Python 3.14.

```powershell
uv sync --locked --extra workflow
uv run --locked --extra workflow pytest -q
```
