# LangGraph synthesis and supplemental research

> Historical phase notes. For current configuration, see the [README](../../README.md).

The legacy executor remains the default. With `INVESTMENT_AGENT_EXECUTOR=langgraph`, supported research requests follow the graph from research through synthesis, Supervisor review, and final formatting. Try `Synthesize: Show my holdings; Search the web for Mars rover camera` to exercise the multi-agent route. The prefix `综合分析：` also requests synthesis explicitly. Single research jobs normally use deterministic formatting.

The evidence registry merges duplicate observations by source and content. It retains different observations, preserves derivation links, and assigns stable citation IDs throughout the turn. The local synthesis model receives a bounded snapshot with source provenance, freshness and limitations, plus recent conversation context and task status. Its schema separates observations, inferences, scenarios, disagreements and limitations. The validator checks citation IDs against the exact supplied snapshot, rejects numerical tokens absent from cited records, and requires distinct origins for a disagreement. These checks cannot independently verify the meaning of a model's claim.

The Supervisor accepts supplemental requests only for operations registered from the current request's vetted public terms. A web search can attempt a source-oriented query using the same terms. A news search can use the general web category to look for additional evidence about the same topic. A missing or stale excerpt can trigger supplemental research without a model call. Model suggestions contain a scope ID and gap category. Content from private records, earlier turns, or fetched pages cannot supply new query terms through this mechanism.

The graph can run independent supplemental tasks in parallel and stops after two passes that launch extra research. Initial and supplemental tasks share a 150-second deadline and 12 reserved search units. Identical searches share one provider request. The model can run up to three times, each bounded by the remaining deadline and a 25-second timeout. The final node formats validated sections, citations and warnings for the existing chat response and passes through portfolio chart data. This step is deterministic. A failed model call leaves source-backed sections available, with a warning.

Run the locked backend regression suite from `backend` with `uv run --locked --extra workflow pytest -q`. The relevant cases are in `tests/test_research_agents.py` and `tests/test_workflow.py`.
