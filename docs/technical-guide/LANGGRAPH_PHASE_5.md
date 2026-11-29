# Portfolio and Economic background refresh

FastAPI schedules two jobs after local database initialization. The server can accept requests while they run. Portfolio calculations run off the event loop. Economic uses the asynchronous calendar, official readings and Polymarket services. These jobs run with either executor and use no model inference. News continues to run on demand.

## Portfolio

The job reads the existing ledger, refreshes missing or due bars through the market service, and warms valuation and the standard one-year history chart. Shorter charts with the same end date can use the latter snapshot. Foreground routes and both Agent executors share the portfolio and market services. The market service retains its existing partial-bar, correction-lookback and failure-backoff rules. A forced foreground market refresh joins any overlapping price ranges refreshed while it was waiting. A later independent forced request can refresh those dates again.

Valuation and chart snapshots are bounded, in-process caches. Their keys account for ledger edits. Quote revisions, market-open and finalization transitions, and cache expiry invalidate cached calculations. The ledger and raw price history stay in the existing SQLite files.

## Economic

Each agency uses its existing SQLite freshness records and incremental event reconciliation. Concurrent refreshes for the same agency share one operation, including manual refreshes while a background request is in flight. A disconnected caller does not cancel a refresh shared with other callers.

The job warms official series for supported releases and queries cached Polymarket probabilities for upcoming events. A new or revised published release can invalidate its readings cache before the ordinary TTL. On a failed readings refresh, the last successful observations are marked stale when available. Readings and prediction caches are kept in process. The event calendar and agency refresh status persist in SQLite.

## Configuration and shutdown

| Environment setting | Default | Effect |
| --- | --- | --- |
| `INVESTMENT_BACKGROUND_ENABLED` | `1` | Set to `0` to disable both background jobs. User-triggered refreshes still work. |
| `INVESTMENT_PORTFOLIO_REFRESH_SECONDS` | 300 | Pause between Portfolio runs. |
| `INVESTMENT_ECONOMIC_REFRESH_SECONDS` | 300 | Pause between Economic runs. |
| `INVESTMENT_PORTFOLIO_CACHE_SECONDS` | 300 | Maximum age for a healthy calculation snapshot. Market transitions and data edits can invalidate it sooner. |
| `INVESTMENT_CALENDAR_CACHE_SECONDS` | 86400 | Agency calendar freshness. Failed or partial refreshes can retry sooner. |
| `INVESTMENT_ECONOMIC_READINGS_CACHE_SECONDS` | 3600 | Official-series freshness. Release revisions and failed refreshes can change when the next attempt occurs. |
| `INVESTMENT_BACKGROUND_SHUTDOWN_SECONDS` | 15 | Time allowed for an active job to reach a clean stopping point before its async waiter is cancelled. |

Shutdown wakes idle jobs and stops new refresh work. An in-flight async provider request can be cancelled after the grace interval. A synchronous market-provider call uses its own network timeout. If it returns after shutdown has been requested, the job discards the uncommitted batch and skips later ranges. A SQLite write already in progress finishes as a transaction. Deduplication and calculation snapshots are scoped to the local backend process.
