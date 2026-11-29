import re
from datetime import date
from datetime import timedelta

import httpx

from ...research.economic_readings import official_readings
from ...research.models import Agency, CHICAGO, Event
from ..tools import ToolResult
from .common import Job, ResearchContext


ECONOMIC_TOPICS = {
    "cpi": (Agency.BLS, "CPI"),
    "jobs report": (Agency.BLS, "Employment Situation"),
    "employment situation": (Agency.BLS, "Employment Situation"),
    "unemployment rate": (Agency.BLS, "Employment Situation"),
    "pce": (Agency.BEA, "Personal Income and Outlays / PCE"),
    "gdp": (Agency.BEA, "GDP"),
    "fed rate decision": (Agency.FED, "FOMC decision"),
    "fomc decision": (Agency.FED, "FOMC decision"),
}
CHINESE_TOPICS = {
    "美国cpi": "cpi", "cpi": "cpi", "美国就业报告": "jobs report",
    "pce": "pce", "gdp": "gdp", "美联储利率决议": "fed rate decision",
}


async def economic_report(ctx: ResearchContext, topic: str | None, intent: str) -> ToolResult:
    now = ctx.now()
    today = now.astimezone(CHICAGO).date()
    agency, event_type = ECONOMIC_TOPICS[topic] if topic else (None, None)
    agencies = [agency] if agency else list(Agency)
    await ctx.calendar.refresh(agencies)
    lookback = 110 if intent == "latest" else 30
    result = ctx.calendar.events(today - timedelta(days=lookback), today + timedelta(days=60), agencies)
    events = [event for event in result.events if event_type is None or event.event_type == event_type
              or (event_type == "FOMC decision" and event.event_type == "FOMC meeting")]
    if intent == "next":
        events = [event for event in events if event.status != "cancelled" and (
            event.scheduled_at_utc >= now if event.scheduled_at_utc else event.end_date >= today
        )][:3]
    elif intent == "latest":
        events = [event for event in events if event.status != "cancelled" and (
            event.scheduled_at_utc <= now if event.scheduled_at_utc else event.end_date < today
        )][-3:]
    else:
        events = [event for event in events if event.display_date >= today][:6]
    sources = []
    states = {status.agency: status for status in result.sources}
    warnings = [f"{status.agency}: {status.status} calendar coverage."
                for status in result.sources if status.status in ("error", "partial", "never")]
    for event in events:
        when = event.display_date.isoformat()
        if event.scheduled_at_utc:
            when = event.scheduled_at_utc.astimezone(CHICAGO).isoformat()
        elif event.end_date != event.event_date:
            when += f" to {event.end_date}; time unpublished"
        sources.append(ctx.add(
            "calendar", f"{event.agency} · {event.title}", f"{event.title} · {when} · {event.status}.",
            url=event.source_url, observed_at=event.scheduled_at_utc, retrieved_at=event.last_verified_at,
            stale=states[event.agency].status in ("error", "partial", "never") or event.status == "unverified",
        ))
    if intent == "latest" and event_type:
        stale = False
        if ctx.economic_service is not None:
            snapshot = await ctx.economic_service.reading(event_type, result.events)
            readings, stale = snapshot.readings, snapshot.stale
        else:
            try:
                readings = await official_readings(event_type, today)
            except (OSError, ValueError, httpx.HTTPError):
                readings = []
        if stale and readings:
            warnings.append("The official series could not be refreshed. Showing the last cached readings.")
        actual_sources = []
        for reading in readings:
            previous = (f"{reading.previous} {reading.unit} ({reading.previous_period})"
                        if reading.previous is not None else "unavailable")
            actual_sources.append(ctx.add(
                "calendar", reading.label,
                f"{reading.label} · Actual {reading.actual} {reading.unit} ({reading.period}); "
                f"Previous {previous}; Forecast unavailable from this official series.",
                url=reading.source, retrieved_at=reading.checked_at, stale=stale,
            ))
        sources = actual_sources + sources
        if not readings:
            warnings.append("Official actual, previous and forecast values are unavailable on this route.")
    elif intent == "next" and events and ctx.polymarket:
        prediction = await ctx.polymarket.for_events(events, today)
        if prediction.unavailable:
            warnings.append("Polymarket was unavailable for at least one scheduled event.")
        for event in events:
            for market in prediction.matches.get(event.id, [])[:2]:
                prices = ", ".join(f"{outcome.label}: {outcome.probability:.1%}" for outcome in market.outcomes[:6])
                sources.append(ctx.add(
                    "calendar", market.title, f"Polymarket implied probabilities · {prices}.",
                    url=market.url, retrieved_at=prediction.checked_at or ctx.now(),
                ))
    if not sources:
        warnings.append("No matching official calendar entries or data in the requested window.")
    return ToolResult(sources, warnings=warnings)


def economic_plan(text: str) -> list[Job]:
    clean = text.strip().rstrip("?.!。？！").casefold()
    if clean in {"economic calendar", "show economic calendar", "upcoming economic events", "经济日历", "查看经济日历"}:
        return [Job("economic", "get_economic_events", lambda ctx: economic_report(ctx, None, "upcoming"), 40)]
    if match := re.fullmatch(r"(?:when is (?:the )?|show (?:the )?)?(next|latest) (.+)", clean):
        intent, topic = match.groups()
        if topic not in ECONOMIC_TOPICS:
            topic = topic.removesuffix(" release").removesuffix(" report")
    elif match := re.fullmatch(r"(下次|最新)\s*(.+?)(?:什么时候公布|何时发布)?", clean):
        intent = "next" if match[1] == "下次" else "latest"
        topic = CHINESE_TOPICS.get(match[2], "")
    else:
        return []
    if topic in ECONOMIC_TOPICS:
        return [Job("economic", "get_economic_events", lambda ctx: economic_report(ctx, topic, intent), 50,
                    search_calls=3 if intent == "next" else 1,
                    parameters={"action": "calendar", "event": topic})]
    return []



def upcoming_window(question: str, default: int = 14) -> int:
    match = re.search(r"(?:next|upcoming|coming|future|未来|接下来)\s*(?:the\s+)?([0-9]{1,2}|一|二|两|三|四|one|two|three|four)\s*(?:个)?(days?|weeks?|天|周|星期)", question, re.I)
    if not match:
        return default
    words = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "one": 1, "two": 2, "three": 3, "four": 4}
    number = int(match[1]) if match[1].isdigit() else words[match[1].casefold()]
    return min(60, max(1, number * (7 if match[2].casefold().startswith("week") or match[2] in {"周", "星期"} else 1)))


async def discover_events(ctx: ResearchContext, days: int) -> ToolResult:
    now = ctx.now()
    today = now.astimezone(CHICAGO).date()
    agencies = list(Agency)
    await ctx.calendar.refresh(agencies)
    through = today + timedelta(days=days)
    result = ctx.calendar.events(today, through, agencies)
    events = [event for event in result.events if event.status != "cancelled" and event.end_date <= through
              and (not event.scheduled_at_utc or event.scheduled_at_utc >= now)]
    priority = set(value[1] for value in ECONOMIC_TOPICS.values()) | {"FOMC meeting", "Producer Price Index", "Retail Sales"}
    events = sorted(events, key=lambda event: (event.event_type not in priority, event.display_date))[:8]
    events.sort(key=lambda event: event.display_date)
    ctx.structured["events"] = [event.model_dump(mode="json") for event in events]
    ctx.structured["calendar_date"] = today.isoformat()
    chinese = bool(re.search(r"[\u3400-\u9fff]", ctx.question))
    window = (f"查询美国 BLS、BEA、美联储官方日历，窗口 {today} 至 {through}（美国中部时间）。"
              if chinese else f"Official US BLS, BEA and Federal Reserve calendars, {today} to {through} (US Central Time).")
    count = (f"列出 {len(events)} 项官方活动。" if chinese else f" {len(events)} official events are listed.")
    sources = [ctx.add("calendar", "经济日历范围" if chinese else "Calendar scope", window + count)]
    for event in events:
        when = (event.scheduled_at_utc.astimezone(CHICAGO).isoformat(timespec="minutes")
                if event.scheduled_at_utc else
                f"{event.event_date} – {event.end_date}" if event.event_date != event.end_date else
                event.display_date.isoformat())
        sources.append(ctx.add("calendar", event.title, f"{event.agency} · {event.title} · {when}",
                               url=event.source_url, observed_at=event.scheduled_at_utc,
                               retrieved_at=event.last_verified_at, stale=event.status == "unverified"))
    warnings = [f"{status.agency}: {status.status} calendar coverage." for status in result.sources
                if status.status in {"error", "partial", "never"}]
    if not events:
        warnings.append("未从官方日历找到该窗口内的活动。" if chinese else "No official events found in this window.")
    return ToolResult(sources, warnings=warnings)


async def match_discovered_events(ctx: ResearchContext) -> ToolResult:
    events = [Event.model_validate(item) for item in ctx.inputs.get("events", [])]
    if not events or ctx.polymarket is None:
        return ToolResult(warnings=["No discovered events or prediction service available for matching."])
    prediction = await ctx.polymarket.for_events(events, date.fromisoformat(ctx.inputs["calendar_date"]))
    chinese = bool(re.search(r"[\u3400-\u9fff]", ctx.question))
    matched = sum(bool(prediction.matches.get(event.id)) for event in events)
    summary = (f"{len(events)} 项日历活动中，有 {matched} 项查到可核实的 Polymarket 对应市场。"
               "盘口百分比反映查询时的市场定价。" if chinese else
               f"Verified Polymarket matches were found for {matched} of {len(events)} calendar events. "
               "Percentages are market-implied at retrieval.")
    sources = [ctx.add("calendar", "预测市场匹配概况" if chinese else "Prediction market coverage", summary,
                       retrieved_at=prediction.checked_at or ctx.now())]
    for event in events:
        matches = prediction.matches.get(event.id, [])
        if not matches:
            label = ("市场数据部分请求失败，未能确认匹配" if prediction.unavailable else "未找到可核实的对应市场")
            sources.append(ctx.add("calendar", event.title,
                                   f"{event.title}：{label}。" if chinese else
                                   f"{event.title}: no verified match in the available results.",
                                   url=event.source_url))
        for market in matches[:2]:
            target = event.title
            if event.event_type in {"FOMC meeting", "FOMC decision"}:
                target = f"{event.end_date} 美联储利率决议" if chinese else f"{event.end_date} Fed rate decision"
            prices = " · ".join(f"{item.label} {item.probability:.1%}" for item in market.outcomes[:6])
            sources.append(ctx.add("calendar", market.title,
                                   f"{target} · {market.title} · "
                                   f"{'Polymarket 隐含概率（市场定价）' if chinese else 'Polymarket implied probabilities'} · {prices}",
                                   url=market.url, retrieved_at=prediction.checked_at or ctx.now()))
    return ToolResult(sources, warnings=[("Polymarket 查询覆盖不完整。" if chinese else "Polymarket coverage was incomplete.")]
                      if prediction.unavailable else [])


def economic_discovery_plan(question: str) -> list[Job]:
    days = upcoming_window(question)
    return [
        Job("economic", "discover_economic_events", lambda ctx: discover_events(ctx, days), 40),
        Job("polymarket", "match_event_probabilities", match_discovered_events, 40, 8,
            dependency="discover_economic_events"),
    ]
