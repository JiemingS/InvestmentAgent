# Phase 7 verification

> Historical phase notes. For current configuration, see the [README](../../README.md).

## Live executor comparison

The tests drove the real FastAPI NDJSON endpoint over loopback on Windows with Python 3.14.2, local Ollama `gemma4:31b`, and a GeForce RTX 5090 with 32,607 MiB of VRAM. They used isolated SQLite databases containing synthetic trades, actual Yahoo quotes, anonymous Exa, and actual public-page retrieval. Background jobs were disabled during timing. The model was warm, the portfolio price cache was seeded, and the mixed prompt included a first search followed by two repetitions. Each executor ran each prompt three times, with executor order alternated. The legacy executor remains the default and fallback.

Prompts were “Show my holdings” and “Synthesize: Show my holdings; Search the web for NASA Artemis mission.” Times below are medians. First activity is the first tool activity record, which can indicate that a tool has started. It is measured separately from the early workflow-status event.

| Request | Legacy end to end | LangGraph end to end | Legacy first activity | LangGraph first activity | Model calls |
| --- | ---: | ---: | ---: | ---: | ---: |
| Portfolio | 2,643 ms | 32 ms | 794 ms | 15 ms | 3 → 0 |
| Portfolio and public research | 7,032 ms | 3,821 ms | 954 ms | 11 ms | 6 → 1 |

Both executors returned portfolio evidence in all three simple runs. Both returned portfolio and public-source evidence for the mixed request. The legacy runs reported a partial result after rejecting an unapproved search proposal; the approved retry still returned evidence. The LangGraph mixed runs completed with cited claims. The small sample and provider variability do not establish population latency percentiles or universal answer-quality differences.

| Request | Backend CPU time, legacy → graph | Backend peak working-set increase | Device-wide GPU memory peak | Ollama and llama-server peak working set |
| --- | ---: | ---: | ---: | ---: |
| Portfolio | 328 → 16 ms | 1.9 → 0.0 MiB | 24,619 MiB → unsampled | 10,050 → unsampled MiB |
| Portfolio and public research | 641 → 141 ms | 4.7 → 0.5 MiB | 24,624 → 24,619 MiB | 12,434 → 11,270 MiB |

Resource columns show medians of per-run observations. The backend working-set figure is the increase above the start of each turn in the common test process. GPU and working-set samples were taken about every 250 ms. Deterministic portfolio turns completed before the sampler obtained a point, and independent call instrumentation recorded zero model calls for those turns. A warm model remained resident between requests, so the per-turn test does not measure unloading, cold starts, or isolated deployment memory.

## Recovery, privacy and failure tests

- **Parallel supplemental research.** The real model ran alongside two controlled public-search scopes. Both supplemental calls reached their provider boundary in the same round. The Supervisor now admits independent tasks together when budget allows, and identical searches share one request while distinct searches can proceed concurrently. A successful supplemental hit clears the superseded empty-search warning from the final summary and retains it in tool activity.
- **Degraded provider.** An injected permanent failure in one supplemental scope left the portfolio and surviving public source in a partial result. The other agent and real local synthesis still ran.
- **Checkpoint recovery.** Reopening SQLite preserved an approval interrupt. After approval, cancelling and reopening again resumed the unfinished task with a real Ollama call. A separate test terminated the isolated worker with a hard process exit during its second task. The parent process reopened the SQLite checkpoint and ran that task with Ollama. Neither test replayed the completed task.
- **Background sync.** With live upstream providers and the legacy executor, Portfolio reused the valuation and chart caches. Economic refreshed the Fed, BEA and BLS calendars, predictive market data and the configured official series. Both background jobs completed with zero model calls. The scheduler created no News job.
- **Privacy.** Both controlled parallel cases rejected a direct private search before provider access. Exactly four approved public queries reached the provider boundary in each case. A synthetic account identifier, account number and holding quantity placed in untrusted excerpts stayed out of outbound queries. Automated gateway tests cover DNS and redirect validation, field permissions and privacy filtering.

Backend regression completed with 155 passing tests. Frontend type checking, production build, and all four browser tests passed. Vite reported a 520 kB minified market-panel chunk. Dependency lock and Git whitespace checks passed.

## Remaining limitations

- Checkpoint recovery covers internal graph runs. A chat interrupted across a restart follows the existing turn-retry path and reruns the request. Private request context and intermediate results are request-local.
- The installed model list contained Gemma without the optional local News embedding model. Automated tests cover embedding and fallback paths with controlled providers; the live comparison did not verify local News embedding generation.
- This was a warm-model test on one workstation. Cold-start, sustained load, multiple simultaneous user streams and long-context throughput were outside the measurement.

The verification used temporary databases and did not use the real portfolio. Raw local samples are in `backend/.pytest_cache/phase7-benchmark-verified.ndjson`, `phase7-scenarios-verified.ndjson`, and `phase7-crash-verified.ndjson`. The scratch harnesses are in that directory. The backend regression suite can be run from `backend` with `uv run --locked --extra workflow pytest -q`.
