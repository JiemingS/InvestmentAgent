"""Validate local semantic selections before constructing executable Agent tasks."""
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .agents.common import Job
from .agents.portfolio import portfolio_curve
from .agents.economic import ECONOMIC_TOPICS, economic_report
from .public_search import PRIVATE
from .tools import (ClockArgs, EventArgs, HistoryArgs, PortfolioArgs, TransactionArgs,
                    calendar, current_values, history, holdings, local_time, transactions, ToolResult)

TICKER_TOKEN = re.compile(r"(?<![A-Za-z0-9.])[A-Z][A-Z0-9]{0,5}(?:[.-][A-Z0-9]{1,3})?(?![A-Za-z0-9.])")
WINDOW_TOKEN = re.compile(r"(?<![0-9])([0-9]{1,3})\s*(?:calendar days?|trading days?|sessions?|days?|个?交易日|天|日)", re.I)

Action = Literal["prices", "holdings", "valuation", "transactions", "portfolio_history", "calendar", "odds", "clock", "direct"]


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Action
    symbols: list[str] = Field(default_factory=list, max_length=5)
    days: int | None = Field(default=None, ge=1, le=90)
    unit: Literal["calendar_days", "completed_sessions"] | None = None
    limit: int | None = Field(default=None, ge=1, le=12)
    past_days: int | None = Field(default=None, ge=0, le=30)
    future_days: int | None = Field(default=None, ge=0, le=60)
    event: str | None = None
    timezone: str | None = None


def explicit_task(question: str) -> list[Job]:
    clean = question.strip().rstrip("?!?.。？！")
    match = re.fullmatch(
        r"(?:what (?:time|date) is it|what day is it|current (?:date|time)|现在几点|今天几号)"
        r"(?: (?:in )?([A-Za-z_]+/[A-Za-z_]+(?:/[A-Za-z_]+)?))?", clean, re.I,
    )
    if match:
        try:
            return jobs_for(question, [Selection(action="clock", timezone=match[1])])
        except ValidationError:
            return []
    symbols = list(dict.fromkeys(TICKER_TOKEN.findall(clean)))
    window = WINDOW_TOKEN.search(clean)
    if len(symbols) == 1 and window and not PRIVATE.search(clean) and re.fullmatch(
        r"(?:show (?:me )?)?[A-Z][A-Z0-9.-]{0,9} (?:price|performance)(?: (?:over|for|in))? "
        r"(?:the )?(?:last|past) [0-9]+ (?:calendar days?|trading days?|days?)"
        r"|(?:帮我|请)?(?:看看|查看)\s*[A-Z][A-Z0-9.-]{0,9}\s*"
        r"(?:最近|过去)\s*[0-9]+\s*(?:交易日|天)\s*(?:的)?(?:表现|走势|涨跌)", clean,
    ):
        unit = "completed_sessions" if re.search(r"trading|sessions?|交易日", window[0], re.I) else "calendar_days"
        try:
            return jobs_for(question, [Selection(action="prices", symbols=symbols, days=int(window[1]), unit=unit)])
        except ValidationError:
            return []
    return []


def jobs_for(question: str, selections: list[Selection], model=None) -> list[Job]:
    jobs = []
    for item in selections:
        match item.action:
            case "prices":
                args = HistoryArgs(symbols=item.symbols, days=item.days or 14, unit=item.unit or "calendar_days")
                job = Job("portfolio", "get_market_history", lambda ctx, args=args: history(ctx, args))
            case "holdings" | "valuation":
                args = PortfolioArgs(symbols=item.symbols)
                handler = holdings if item.action == "holdings" else current_values
                name = "get_portfolio" if item.action == "holdings" else "get_current_valuations"
                job = Job("portfolio", name, lambda ctx, args=args, handler=handler: handler(ctx, args))
            case "transactions":
                args = TransactionArgs(symbols=item.symbols, limit=item.limit or 8)
                job = Job("portfolio", "get_transactions", lambda ctx, args=args: transactions(ctx, args))
            case "portfolio_history":
                days = item.days or 30
                job = Job("portfolio", "get_portfolio_history", lambda ctx, days=days: portfolio_curve(ctx, days))
            case "direct":
                from .registry import AGENT_REGISTRY

                async def answer(_ctx):
                    message = await model.chat([
                        {"role": "system", "content": AGENT_REGISTRY["general"].system_prompt},
                        {"role": "user", "content": question},
                    ])
                    if not (text := message.get("content", "").strip()):
                        raise ValueError("The local model returned an empty answer.")
                    return ToolResult(notes=[text[:3500]])

                job = Job("general", "answer_stable_question", answer, 30)
            case "calendar":
                if item.event:
                    topic = item.event
                    job = Job("economic", "get_economic_events",
                              lambda ctx, topic=topic: economic_report(ctx, topic, "next"), 50, 3)
                else:
                    args = EventArgs(past_days=item.past_days if item.past_days is not None else 7,
                                     future_days=item.future_days if item.future_days is not None else 14)
                    job = Job("economic", "get_economic_events", lambda ctx, args=args: calendar(ctx, args), 40)
            case "odds":
                if item.event not in ECONOMIC_TOPICS:
                    raise ValueError("An identified public economic event is required.")
                topic = item.event
                job = Job("economic", "get_prediction_markets",
                          lambda ctx, topic=topic: economic_report(ctx, topic, "next"), 50, 3)
            case "clock":
                args = ClockArgs(timezone=item.timezone or "America/Chicago")
                job = Job("general", "get_local_datetime", lambda ctx, args=args: local_time(ctx, args), 2)
        jobs.append(Job(job.agent, job.name, job.run, job.seconds, job.search_calls, question,
                        parameters=item.model_dump(exclude_none=True)))
    return jobs
