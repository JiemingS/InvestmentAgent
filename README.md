# Personal Investment Intelligence Agent

The app combines a local USD portfolio, cached Yahoo Finance daily prices, an official US economic calendar, financial news research, and a local Gemma agent in a React and FastAPI interface.

See the [项目总结](docs/PROJECT_SUMMARY.zh-CN.md) for implemented features, architectural decisions, and current scope. See the technical guide for architecture, data flow, integration setup, and troubleshooting. [English](docs/technical-guide/TECHNICAL_GUIDE.en.md) · [简体中文](docs/technical-guide/TECHNICAL_GUIDE.zh-CN.md)

## Start on Windows

Install Python 3.14, uv, and Node.js 24 with npm. Double-click `Start-InvestmentAgent.cmd` to start the app and open it in your default browser. The launcher reuses a running Ollama server or looks for Ollama on PATH and in the sibling `Ollama` folder. If Ollama or `gemma4:31b` is unavailable, the portfolio still starts.

To launch only the development servers from PowerShell, run:

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File .\scripts\dev-start.ps1
```

Open [the portfolio](http://127.0.0.1:5173) or [the FastAPI documentation](http://127.0.0.1:8000/docs). The launcher checks ports 8000 and 5173 by default. Use `-BackendPort` and `-FrontendPort` for another local instance with separate database paths. It installs locked dependencies on first use or when dependencies change. It checks local models and starts both servers on loopback. Stop it with Ctrl+C, then launch it again to restart. See [.env.example](.env.example) for environment defaults and optional credentials. Set overrides in the shell that runs the launcher.

## Ledger and calculations

- Transactions accept USD, fractional shares, buy/sell fees, and US-style ticker symbols. Tickers are checked for format at entry. The market provider verifies that a listing returns USD data in the US Eastern exchange timezone.
- Trades are processed by trade date, then transaction ID for same-day trades. Every insert, edit, and delete revalidates the chronological ledger in the same SQLite write transaction. Actions that would leave a historical position short return HTTP 409.
- Buy fees increase cost basis. Sell fees decrease proceeds. A sale realizes net proceeds minus the weighted-average cost allocated to the shares sold. Closing a position allocates any remaining basis to the final sale.
- Net cash contributed is purchase costs less net sale proceeds for the recorded trades. Remaining basis and realized P&L are tracked separately. API responses carry decimal values as strings. The UI rounds dollar amounts to cents for display.
- Splits apply to previously held shares before trades on the effective date, and total cost basis is carried forward. Enter trades in the actual quantities and prices on the trade date. Distributions are available as market-data records. Dividend cash, reinvestment, and cash in lieu of fractional split shares are outside the ledger model.

## Market prices and valuation

- The chart and portfolio routes share `MarketDataService`. SQLite is read first. The service fills missing trading sessions, newest ranges first, and overlaps up to two prior sessions when refreshing the newest finalized range. A first request for an older interval may also fill the gap through the present to discover later splits.
- NYSE regular-session hours determine expected bars for supported US listings, including holidays and early closes. An in-progress bar has a 15-minute refresh TTL and stays provisional until one hour after the scheduled close. Quotes may be delayed. Failures retain cached bars and their timestamps. Automatic retries are held for 15 minutes per symbol after a failed range. Use **Refresh prices** to force a refresh.
- Yahoo split-adjusted OHLC is converted to the share basis in effect on each trading day, using the later split ratios. Adj Close, volume and dividend amounts are stored as supplied by Yahoo when a row is fetched. Adj Close can be restated by Yahoo and may differ by fetch vintage; it is for reference and is excluded from valuation. Use a full-range force refresh to rebuild earlier bars after a historical provider correction.
- Historical value uses the positions after that day's recorded trades, multiplied by that session's finalized close. It is a holdings-only market value series. Sessions with a missing quote for any held symbol are shown as gaps. Current valuation can use partial or older cached prices and shows their age. If a symbol has no usable price, the total valuation and unrealized P&L are unavailable.
- The FastAPI documentation lists the price history, force refresh, current valuation, and historical valuation endpoints. A first refresh of a large ledger can take longer than a cached read.

## Data and migrations

The default databases are `.data/portfolio.sqlite3`, `.data/research.sqlite3`, and `.data/agent.sqlite3` under the repository root. Set `INVESTMENT_DB_PATH`, `INVESTMENT_RESEARCH_DB_PATH`, or `INVESTMENT_AGENT_DB_PATH` to an absolute path to override a database location. Keep the paths separate. The application applies sequential migrations on startup and records each schema version in `PRAGMA user_version`.

To back up the database, stop the backend and copy the SQLite file to a private location. To restore, stop the backend, save a copy of the current file, replace it with the backup, and restart. Back up before upgrading schema versions.

## Economic calendar

- **Economic calendar** supports upcoming and historical date ranges, agency and event-type filters, and chronological sorting. The Fed adapter reads FOMC meeting ranges and published releases. The BEA adapter covers national GDP and Personal Income and Outlays, including the PCE release. BLS covers CPI, PPI, and the Employment Situation.
- Timestamps are normalized to UTC and displayed in America/Chicago. Published date-only events remain date-only. The app retains successful data when a refresh fails and shows source links, coverage, and verification status.
- The calendar refreshes daily while the server runs and checks for a due refresh when opened. Use **Refresh official sources** to refresh on demand. Historical coverage depends on what the agency publishes and what has previously been cached.
- The BLS adapter requests the official feed. If automated access is denied, download the official `.ics` export from [the BLS schedule](https://www.bls.gov/schedule/news_release/) and choose **Import official BLS .ics**. Set the optional `INVESTMENT_BLS_CONTACT` environment variable to a contact email for the automated request's User-Agent under the [BLS terms](https://www.bls.gov/bls/blsterms.htm).

## Financial research

- **Local Agent → News Search** sends the public topic or ticker and the selected 7-, 30-, or 90-day window to Exa MCP. It has no access to the transaction ledger. Search results are cached for 30 minutes and page excerpts for one day. When possible, an unavailable provider returns existing excerpts or results with a stale notice.
- The app can use Exa anonymously, subject to provider limits. Set `EXA_API_KEY` in the backend environment before launching to use your account's quota. [Exa MCP](https://exa.ai/docs/get-started/exa-mcp) · [Exa pricing](https://exa.ai/pricing)
- **Read page excerpt** uses the backend's public fetch gateway. It checks robots rules, validates each HTTPS destination and redirect, and connects only to a checked public IP. Sites can still decline automated retrieval. The app stores short excerpts, source URLs, and separate publication, search, and retrieval times.
- The API docs cover `/api/events`, `/api/events/refresh`, `/api/events/bls/import`, `/api/research/recent`, `/api/research/search`, and `/api/research/articles/{article_id}/fetch`.

## Local Gemma Agent

Start Ollama with `ollama serve` if its desktop app or server is not running. The app connects to the installed `gemma4:31b` model at `http://127.0.0.1:11434`. For a different local port, set `INVESTMENT_OLLAMA_URL` to its literal loopback HTTP origin. Then start the development app and open **Local Agent**. The example button fills a VOO and QQQM question.

- The local LLM Supervisor receives each new chat request and its relevant context. It chooses capabilities, parameters, and task dependencies. LangGraph validates and checkpoints the plan, runs independent tasks in parallel, and limits supplemental research. The Supervisor receives the available agent definitions from the [Agent Registry](backend/app/agent/registry.py) on each planning call and delegates by capability. It selects General when public research, a local clock, or a stable conceptual answer is useful.
- General questions can receive a direct response without tools or citations. Current data and local records require evidence, and mixed questions combine sourced facts with model interpretation. For current date, time and weekday questions, the local clock defaults to America/Chicago and accepts an explicit IANA time zone.
- The Agent can search public topics across domains through Exa, then fetch by source ID from the same turn. News Search runs separately from chat and uses Exa's news category.
- Agent search uses the current question's approved public wording or a validated rewrite generated from that public wording alone. Account fields, transaction amounts, prior turns, and ledger-derived ticker lists stay out of search. Valuation can request public ticker and date ranges from Yahoo.
- Synthesis first assesses evidence sufficiency and reports material gaps with their importance, subquestions, and suggested research. The Supervisor can select a specialist or General even when the original plan had no approved public search. Supplemental queries use approved public wording or service-owned public scopes. LangGraph merges the new evidence and reruns Synthesis within two supplemental rounds, the search budget, and the deadline.

Synthesis writes a natural answer with cited facts, conditional analysis, forecasts, or recommendations as appropriate. Final Output validates references and figures, reviews factual attribution in analytical paragraphs, and returns validation feedback for revision. The chat preserves validated prose, citations, charts, and unresolved gaps.

The [external gateway guide](docs/technical-guide/LANGGRAPH_PHASE_4.md) describes provider capabilities, query handling and the public-fetch boundary.
- Investment-journey questions use a full-ledger overview and chronological milestones. The answer separates the local timeline, current economic evidence, interpretations, scenarios, and conditional recommendations. If public evidence is insufficient, the Agent can still summarize local records and disclose the economic evidence gap.
- Trading-session queries use completed exchange sessions, distinct from calendar-day lookbacks. The Agent displays average cost, valuation and whole-portfolio weights when available, and compares price-only changes over matched session dates. Missing quotes, unavailable weights and failed page fetches remain visible.
- The workflow limits retries and supplemental research. The chat UI streams activity and supports cancellation.
- The **Local Agent** sidebar creates, restores, renames, and deletes conversations in the separate `.data/agent.sqlite3` database. Reloading restores the selected conversation with original answers and evidence. See [data storage](docs/DATA_STORAGE.md) for paths, retention, context limits, and restart behavior.
- Use **Quick Prompts → Manage** above the composer to add, edit, delete, or reorder reusable prompts. A prompt button sends its saved body through the normal chat flow while preserving any unsent draft.
- Use `POST /api/agent/chat` for a JSON result or `POST /api/agent/chat?stream=true` for newline-delimited activity and the final result.

The development server is designed for local use. Portfolio and conversation APIs have no login or authentication layer.

### Agent executor

LangGraph Multi-Agent is the sole executor. Startup opens and migrates the local databases before accepting traffic. An unsupported chat request returns HTTP 422 or a terminal stream error.

The workflow writes checkpoints to `workflow.sqlite3` beside the portfolio database. Use **Resume** in a saved chat to continue the original request after an interruption or supply a pending approval. Saved answers, citations and charts remain readable. Unfinished requests from the retired executor remain in their conversation marked interrupted and can be submitted as new turns.

Install the local News embedding model with `ollama pull bge-m3`. Set `INVESTMENT_EMBEDDING_MODEL` to override it. Inference defaults to one model request at a time. Tune the local queue with `INVESTMENT_INFERENCE_CONCURRENCY`, `INVESTMENT_INFERENCE_QUEUE_TIMEOUT` in seconds, and `INVESTMENT_OLLAMA_CONTEXT_SIZE`.



## Background refresh

The backend starts Portfolio and Economic refresh jobs after opening its local databases. Startup does not wait for providers. Portfolio warms cached prices, valuation and the standard history chart. Economic refreshes calendars and eligible official readings and prediction-market data. Both jobs share their data services with API and Agent requests.

Set `INVESTMENT_BACKGROUND_ENABLED=0` to disable background refresh while keeping refreshes triggered by user requests. News is fetched on demand. The [background refresh guide](docs/technical-guide/LANGGRAPH_PHASE_5.md) lists interval and cache settings.

Open **Agent status** in the lower-right corner from any view to see chat and background tasks separately, pending approvals, Ollama connectivity, configured models, and the inference queue. In chat, **Agent activity** shows the current turn’s tool details and data freshness. The [status API guide](docs/technical-guide/LANGGRAPH_PHASE_6.md) describes the events and polling endpoint.

## Verification

See the [Phase 9 verification report](docs/technical-guide/LANGGRAPH_PHASE_9.md) for the real Ollama and Chrome checks.

```powershell
uv --directory backend run --locked pytest
npm.cmd --prefix frontend ci --no-audit --no-fund
npm.cmd --prefix frontend run typecheck
npm.cmd --prefix frontend run build
npm.cmd --prefix frontend test
```

The Quick Prompts browser tests use an installed Chrome executable. Set `CHROME_PATH` to override its location.

The [Phase 7 verification report](docs/technical-guide/LANGGRAPH_PHASE_7.md) records the local Ollama measurements, the supplemental research fixes, and the remaining limitations.

## Open integrations

FRED historical macroeconomic series are outside the current integration.
