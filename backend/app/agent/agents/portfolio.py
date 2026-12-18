import asyncio
import re
from datetime import timedelta
from decimal import localcontext

from ...valuation import portfolio_history
from ..tools import HistoryArgs, PortfolioArgs, ToolResult, TransactionArgs, _amount, _shares, _yahoo_url, current_values, history, holdings, transactions
from .common import Job, ResearchContext


async def valuations(ctx: ResearchContext) -> ToolResult:
    result = await current_values(ctx, PortfolioArgs())
    if not result.sources and not result.warnings:
        result.sources.append(ctx.add("portfolio", "Local portfolio valuation", "No open positions to value."))
    return result


def _chinese(question: str) -> bool:
    return bool(re.search(r"[\u3400-\u9fff]", question))


async def portfolio_performance(ctx: ResearchContext) -> ToolResult:
    valuation = await ctx.valuation([])
    summary = valuation.summary
    zh = _chinese(ctx.question)
    missing = "暂无完整报价" if zh else "unavailable"

    def money(value):
        return _amount(value) if value is not None else missing

    def percent(pnl, basis):
        with localcontext() as context:
            context.prec = 64
            return f"{pnl / basis:+.2%}" if pnl is not None and basis > 0 else ("不适用" if zh else "not available")

    updates = [row.quote_updated_at for row in valuation.positions if row.quote_updated_at is not None]
    mark = "（含未收盘报价）" if summary.is_partial and zh else " (includes intraday quotes)" if summary.is_partial else ""
    as_of = summary.quote_as_of.isoformat(timespec="minutes") if summary.quote_as_of else missing
    overview = ctx.add(
        "portfolio", "投资组合估值 · 本地交易账本与 Yahoo Finance" if zh else "Portfolio valuation · local ledger and Yahoo Finance",
        (f"当前持仓总市值 {money(summary.market_value)}{mark}，剩余成本基础 {money(summary.remaining_cost_basis)}。"
         f"未实现盈亏 {money(summary.unrealized_pnl)}，相对剩余成本的未实现收益率 "
         f"{percent(summary.unrealized_pnl, summary.remaining_cost_basis)}。"
         f"累计再投资分红 {money(summary.reinvested_dividends)}，净投入本金 {money(summary.net_cash_contributed)}，总盈亏 {money(summary.total_pnl)}，相对累计外部买入资金的简单总收益率 {percent(summary.total_pnl, summary.total_buy_cash)}。 "
         f"账本累计已实现盈亏 {money(summary.realized_pnl)}。估值覆盖截至 {as_of}。") if zh else
        (f"Current market value {money(summary.market_value)}{mark}; remaining cost basis {money(summary.remaining_cost_basis)}. "
         f"Unrealized P&L {money(summary.unrealized_pnl)} "
         f"({percent(summary.unrealized_pnl, summary.remaining_cost_basis)} on remaining cost). "
         f"Reinvested dividends {money(summary.reinvested_dividends)}; net cash contributed {money(summary.net_cash_contributed)}; total P&L {money(summary.total_pnl)} ({percent(summary.total_pnl, summary.total_buy_cash)} on cumulative external buy cash). "
         f"Lifetime realized P&L {money(summary.realized_pnl)}. Valuation coverage as of {as_of}."),
        observed_at=summary.quote_as_of, retrieved_at=max(updates, default=ctx.now()), stale=summary.is_stale,
    )
    sources = [overview]
    for row in valuation.positions[:12]:
        sources.append(ctx.add(
            "portfolio", f"{row.symbol} · Yahoo Finance",
            (f"{row.symbol}：{_shares(row.shares)} 股，市值 {money(row.market_value)}，成本 {money(row.remaining_cost_basis)}，"
             f"未实现盈亏 {money(row.unrealized_pnl)}（{percent(row.unrealized_pnl, row.remaining_cost_basis)}）。") if zh else
            (f"{row.symbol}: {_shares(row.shares)} shares; value {money(row.market_value)}; "
             f"cost {money(row.remaining_cost_basis)}; unrealized P&L {money(row.unrealized_pnl)} "
             f"({percent(row.unrealized_pnl, row.remaining_cost_basis)})."),
            url=_yahoo_url(row.symbol), observed_at=row.quote_as_of, retrieved_at=row.quote_updated_at or ctx.now(),
            stale=row.is_stale,
        ))
    warnings = []
    if summary.market_value is None:
        warnings.append("部分持仓缺少报价，总市值和未实现盈亏暂无法计算。" if zh else
                        "Missing prices prevent a complete current valuation.")
    if len(valuation.positions) > 12:
        warnings.append("个别资产明细仅展示前 12 项，组合汇总覆盖全部持仓。" if zh else
                        "The position breakdown shows up to 12 positions; totals cover all positions.")
    return ToolResult(sources, warnings=warnings)


async def portfolio_curve(ctx: ResearchContext, days: int) -> ToolResult:
    end = ctx.market.today()
    start = end - timedelta(days=days - 1)
    trades = await ctx.trades([])
    if ctx.portfolio_service is not None:
        ctx.chart = await asyncio.to_thread(ctx.portfolio_service.history, trades, start, end)
    else:
        ctx.chart = await asyncio.to_thread(portfolio_history, trades, ctx.market, start, end)
    zh = _chinese(ctx.question)
    points = ctx.chart.points
    available = sum(point.market_value is not None for point in points)
    title = "历史市值 · 本地账本与 Yahoo Finance 收盘价" if zh else "Portfolio history · local ledger and Yahoo Finance closes"
    warnings = []
    if ctx.chart.warnings:
        warnings.append("部分历史行情可能来自缓存，或行情服务覆盖不完整。" if zh else
                        "Some historical prices may be cached or have limited provider coverage.")
    if available < len(points):
        warnings.append("部分交易日缺少完整估值，图表保留空缺。" if zh else
                        "Some trading days lack complete valuations; gaps are shown in the chart.")
    if period := ctx.chart.period:
        with localcontext() as context:
            context.prec = 64
            movement = _amount(period.end_value - period.start_value)
        text = (
            f"{period.start} 至 {period.end}，持仓市值从 {_amount(period.start_value)} 变为 {_amount(period.end_value)}"
            f"（变动 {movement}）。期间买入支出 {_amount(period.buy_cash)}，卖出回款 {_amount(period.sell_cash)}。"
            f"扣除净买入资金后，持仓价值变动为 {_amount(period.trade_adjusted_change)}。"
            "区间按收盘估值计，交易资金按含费用的买入及扣费后的卖出计算；该数额不含未记账的分红或现金余额，也不是投资回报率。"
        ) if zh else (
            f"From {period.start} to {period.end}, holdings value moved from {_amount(period.start_value)} to "
            f"{_amount(period.end_value)} (change {movement}). Purchases used {_amount(period.buy_cash)} and sales "
            f"returned {_amount(period.sell_cash)}. The change after adjusting for net trading cash was "
            f"{_amount(period.trade_adjusted_change)}. This dollar measure uses close-to-close values and trades "
            "net of fees. It excludes unrecorded dividends and cash balances."
        )
    else:
        text = (f"区间内取得 {available} 个有效收盘估值。缺少至少两个完整的区间端点，无法计算扣除交易资金后的变动。"
                if zh else f"{available} finalized valuations are available; two complete endpoints are required for a cash-adjusted comparison.")
    return ToolResult([ctx.add("portfolio", title, text,
                               retrieved_at=ctx.chart.quote_updated_at or ctx.now(), stale=bool(warnings))],
                      warnings=warnings)


PORTFOLIO_ANALYSIS = "get_portfolio_performance"
PORTFOLIO_CHART = "get_portfolio_history"


def portfolio_intents(question: str) -> list[Job]:
    parts = [part.strip() for part in re.split(r"[?？.!。！；;]+", question) if part.strip()]
    if not parts:
        return []
    result = []
    for part in parts:
        if re.fullmatch(r"(?:我(?:目前|现在)?的)?(?:投资)?组合(?:的)?表现(?:如何|怎么样)|how (?:is|has) my (?:investment )?portfolio (?:doing|performed)|(?:show )?my portfolio performance", part, re.I):
            result.append(Job("portfolio", PORTFOLIO_ANALYSIS, portfolio_performance))
        elif match := re.fullmatch(
            r"(?:请|帮我)?(?:生成|绘制|显示|画)(?:我的)?(?:(?:最近|过去)\s*([1-9][0-9]?)\s*天(?:的)?)?"
            r"(?:历史)?(?:组合)?市值(?:曲线|图)|(?:chart|plot|show) (?:my )?(?:historical )?portfolio market value"
            r"(?: (?:over|for) (?:the )?last ([1-9][0-9]?) days)?", part, re.I,
        ):
            days = int(match[1] or match[2] or 30)
            result.append(Job("portfolio", PORTFOLIO_CHART, lambda ctx, days=days: portfolio_curve(ctx, days)))
        else:
            return []
    return list({job.name: job for job in result}.values())


def portfolio_plan(question: str) -> list[Job]:
    if jobs := portfolio_intents(question):
        return jobs
    text = question.strip().rstrip("?.!。？！").casefold()
    prefix = r"(?:(?:show|list|give me|what are|what is|what's)\s+)?(?:me\s+)?(?:my|our)\s+"
    if re.fullmatch(prefix + r"(?:portfolio|holdings|positions|cost basis)|(?:查看|显示)?我的(?:持仓|组合|成本)", text):
        return [Job("portfolio", "get_portfolio", lambda ctx: holdings(ctx, PortfolioArgs()))]
    if re.fullmatch(prefix + r"(?:latest |recent )?(?:transactions|trades)|(?:查看|显示)?我的(?:近期|最近)?交易记录", text):
        return [Job("portfolio", "get_transactions", lambda ctx: transactions(ctx, TransactionArgs()))]
    if re.fullmatch(prefix + r"(?:portfolio (?:value|valuation|allocation|weights)|unrealized (?:p&l|gains|losses))"
                    r"|(?:查看|显示)?我的(?:组合估值|持仓权重|资产配置|未实现盈亏)", text):
        return [Job("portfolio", "get_current_valuations", valuations)]
    if match := re.fullmatch(
        prefix + r"portfolio (?:history|performance)(?: (?:over|for) (?:the )?(?:last |past )?([1-9][0-9]?) (?:calendar )?days)?"
        r"|(?:查看|显示)?我的组合历史(?:（([1-9][0-9]?)天）)?", text,
    ):
        days = int(match[1] or match[2] or 30)
        return [Job("portfolio", "get_portfolio_history", lambda ctx: portfolio_curve(ctx, days))]
    if match := re.fullmatch(
        r"(?i:show|get|compare) ((?:[A-Z][A-Z0-9]{0,5})(?:(?: and |, ?)[A-Z][A-Z0-9]{0,5}){0,3})"
        r" (?:prices|price history) (?:for|over) (?:the )?(?:last )?"
        r"([1-9][0-9]?) (calendar days?|(?:completed )?trading (?:days?|sessions?))",
        question.strip().rstrip("?.!"),
    ):
        symbols = re.findall(r"[A-Z][A-Z0-9]*", match[1])
        days = int(match[2])
        if days <= 90:
            unit = "calendar_days" if match[3].startswith("calendar") else "completed_sessions"
            args = HistoryArgs(symbols=symbols, days=days, unit=unit)
            return [Job("portfolio", "get_market_history", lambda ctx: history(ctx, args),
                        parameters={"action": "prices", **args.model_dump()})]
    return []
