# LangGraph research agents

> Historical phase notes. For current configuration, see the [README](../../README.md).

The legacy executor remains the default. Set `$env:INVESTMENT_AGENT_EXECUTOR = 'langgraph'` before starting the Windows launcher to use the new routes. The planner dispatches explicit requests without calling a model. Separate independent requests with a semicolon to run them in the same workflow, within the search and parallelism budgets. Requests the deterministic planner cannot resolve use the existing Agent.

| Agent | Example prompt | Services and evidence |
| --- | --- | --- |
| Portfolio | Show my holdings | Local transactions, valuation and market history. “Show my portfolio history” adds `portfolio_chart` in the same shape as the existing portfolio history API. |
| Economic | When is the next CPI release? | Official economic calendar and a separate Polymarket match where available. “Latest GDP”, “Latest PCE”, “Latest CPI”, “Latest jobs report” and “Latest Fed rate decision” can return time-series readings with their periods, units and source. The forecast is unavailable when the series does not supply one. |
| News | Find news about Mars exploration | Existing Exa, local article library and optional RSS/Atom feeds. The index caches body chunks, embeddings and supported summaries in SQLite. Results identify full or partial body, excerpt, or headline evidence. |
| Polymarket | Polymarket history for Will Artemis launch in 2027? | Shared Gamma client and public CLOB price history. Use the exact market question, event title or slug. Results distinguish provider unavailability from a search with no matching market. |
| General | Search the web for Mars rover camera | Open-topic Exa search and source-ID-based public web fetch. Fetched excerpts remain attributed to their sources. |

The news index optionally reads up to two public feed URLs from `INVESTMENT_NEWS_FEEDS`, comma-separated. `INVESTMENT_EMBEDDING_MODEL` selects a local Ollama model and defaults to `embeddinggemma`. If embeddings or the local summarizer are unavailable, news results can use keyword-ranked excerpts and report the limitation. The existing research database migration adds the document and digest tables. Reverting to the legacy executor works with the migrated database in this version.

The request adapters reuse the existing public query restrictions. Portfolio data, previous turns and fetched text cannot construct new queries for these routes. The research results use the existing evidence and activity stream. See [Phase 3](LANGGRAPH_PHASE_3.md) for cross-agent synthesis and supplemental research.

Implementation references [Ollama embeddings](https://docs.ollama.com/api/embed), [BLS Public Data API](https://www.bls.gov/developers/api_signature_v2.htm), [FRED GDP](https://fred.stlouisfed.org/series/GDPC1), [FRED PCE](https://fred.stlouisfed.org/series/PCEPI), and [Polymarket price history](https://docs.polymarket.com/api-reference/markets/get-prices-history).
