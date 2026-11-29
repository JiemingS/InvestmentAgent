import re

from ..tools import ToolResult
from .common import Job, ResearchContext, public_topic


async def prediction_report(ctx: ResearchContext, topic: str, include_history: bool) -> ToolResult:
    assert ctx.polymarket is not None
    result = await ctx.polymarket.for_topic(topic, include_history=include_history)
    if result.unavailable:
        return ToolResult(warnings=["Polymarket search was unavailable. Match status could not be determined."])
    if not result.markets:
        return ToolResult([ctx.add("market", "Polymarket search", "No Matching Market Found.",
                                   url="https://polymarket.com/", retrieved_at=result.checked_at)])
    sources, warnings = [], []
    for market in result.markets:
        prices = ", ".join(f"{outcome.label}: {outcome.probability:.1%}" for outcome in market.outcomes[:8])
        notes = [f"Polymarket implied probabilities · {prices}.", f"Market status: {market.status}."]
        if market.end_date:
            notes.append(f"Listed end date: {market.end_date}.")
        if market.liquidity is not None:
            notes.append(f"Liquidity: {market.liquidity:,.2f}.")
        if market.volume is not None:
            notes.append(f"Volume: {market.volume:,.2f}.")
        if include_history and market.history:
            first, last = market.history[0], market.history[-1]
            notes.append(f"{market.history_outcome} historical prices: {first.probability:.1%} "
                         f"at {first.at.isoformat()} → {last.probability:.1%} at {last.at.isoformat()} "
                         f"({len(market.history)} observations).")
        elif include_history:
            warnings.append(f"Historical prices unavailable for {market.title}.")
        if market.criteria:
            notes.append(f"Platform resolution criteria · {market.criteria}")
        sources.append(ctx.add(
            "market", market.title, " ".join(notes), url=market.url, retrieved_at=result.checked_at,
        ))
    return ToolResult(sources, warnings=warnings)


def prediction_plan(question: str) -> list[Job]:
    clean = question.strip().rstrip("?.!。？！")
    if match := re.fullmatch(
        r"(?i:(?:search |check )?polymarket(?: (odds|probability|history))? (?:for|on|about) (.+))", clean,
    ):
        mode, proposal = match.groups()
        if topic := public_topic(question, proposal):
            include_history = bool(mode and mode.casefold() == "history")
            return [Job("polymarket", "get_prediction_markets", lambda ctx: prediction_report(ctx, topic, include_history),
                        seconds=20, search_calls=4 if include_history else 1)]
    return []
