"""Research plans for a public US market review."""
import asyncio
from datetime import timedelta
from decimal import Decimal, localcontext

from ...exchange import market_sessions
from ...yahoo import US_BENCHMARKS
from ..tools import ToolResult, _yahoo_url
from .common import Job, ResearchContext
from .economic import economic_report
from .news import news_report

MARKET_QUERY = "US stock market weekly recap S&P 500 Dow Jones Nasdaq Composite"


async def benchmark_report(ctx: ResearchContext, weekly: bool) -> ToolResult:
    today = ctx.market.today()
    now = ctx.market.clock()
    this_monday = today - timedelta(days=today.weekday())
    session_end = this_monday + timedelta(days=6) if weekly else today
    calendar = market_sessions(today - timedelta(days=24), session_end)
    unfinished_week = weekly and any(s.date >= this_monday and not s.is_final(now) for s in calendar)
    sessions = [s.date for s in calendar if s.is_final(now) and (not unfinished_week or s.date < this_monday)]
    if len(sessions) < 2:
        return ToolResult(warnings=["未找到可比较的美股已收盘交易日。"])
    end = sessions[-1]
    monday = end - timedelta(days=end.weekday())
    start = next((day for day in reversed(sessions) if day < monday), None) if weekly else sessions[-2]
    if not start:
        return ToolResult(warnings=["缺少所需区间的基准收盘日。"])
    histories = await asyncio.gather(*(asyncio.to_thread(ctx.market.get_market_history, symbol, start, end)
                                        for symbol in US_BENCHMARKS), return_exceptions=True)
    sources, warnings, changes = [], [], []
    zh = any("\u3400" <= char <= "\u9fff" for char in ctx.question)
    for (symbol, label), history in zip(US_BENCHMARKS.items(), histories, strict=True):
        closes = {} if isinstance(history, Exception) else {
            bar.date: bar for bar in history.bars if bar.is_final
        }
        if start not in closes or end not in closes or closes[start].close <= 0:
            warnings.append(f"{label} 缺少区间所需的收盘价。" if zh else f"{label} lacks a required closing price.")
            continue
        left, right = closes[start], closes[end]
        with localcontext() as arithmetic:
            arithmetic.prec = 64
            change = (right.close / left.close - Decimal(1)) * 100
        changes.append(change)
        text = (f"{label}：{start} 收于 {left.close:,.2f}，{end} 收于 {right.close:,.2f}，"
                f"已收盘区间变动 {change:+.2f}%。") if zh else (
                f"{label}: {start} close {left.close:,.2f}, {end} close {right.close:,.2f}; change {change:+.2f}%.")
        sources.append(ctx.add("market", f"{label} · Yahoo Finance", text, url=_yahoo_url(symbol),
                               observed_at=right.price_as_of, retrieved_at=right.updated_at, stale=history.is_stale))
    if sources:
        gain = sum(change > 0 for change in changes)
        down = sum(change < 0 for change in changes)
        flat = len(changes) - gain - down
        scope = ("最近已完成交易周" if weekly else "最近已收盘交易日") if zh else (
            "latest completed trading week" if weekly else "latest completed trading session")
        overview = (f"{scope}（基准收盘日 {start}，末次收盘日 {end}），"
                    f"有完整报价的 {len(changes)} 项主要指数中，{gain} 项上涨、{down} 项下跌、{flat} 项持平。") if zh else (
                    f"Over the {scope} ({start} close to {end} close), "
                    f"{gain} of {len(changes)} covered benchmarks rose, {down} fell and {flat} were flat.")
        sources.insert(0, ctx.add("market", "主要股指概况" if zh else "Benchmark overview",
                                  overview, derived_from=sources.copy()))
    return ToolResult(sources, warnings=warnings)


def market_review_plan(weekly: bool) -> list[Job]:
    return [
        Job("portfolio", "get_us_benchmark_performance", lambda ctx: benchmark_report(ctx, weekly), 50),
        Job("news", "research_market_news", lambda ctx: news_report(ctx, MARKET_QUERY, broad_market=True), 65, 5,
            public_query=MARKET_QUERY),
        Job("economic", "get_economic_events", lambda ctx: economic_report(ctx, None, "upcoming"), 40),
    ]
