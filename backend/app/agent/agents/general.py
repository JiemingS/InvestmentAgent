import re

from ...research.mcp_research import ResearchError
from ..tools import FetchArgs, SearchArgs, ToolResult, fetch, web_search
from .common import Job, ResearchContext, public_topic


async def general_report(ctx: ResearchContext, topic: str) -> ToolResult:
    report = await web_search(ctx, SearchArgs(query=topic))
    for source_id in report.sources[:2]:
        try:
            await fetch(ctx, FetchArgs(source_id=source_id))
        except ResearchError:
            report.warnings.append("A full page was unavailable. Search evidence was retained.")
    for source_id in report.sources:
        source = ctx.evidence[source_id]
        if source.excerpt:
            label = "Page excerpt" if source.fetched_at else "Search excerpt"
            ctx.evidence[source_id] = source.model_copy(update={
                "text": f"{source.text} {label} · {source.excerpt[:400]}",
            })
    return report


def general_plan(question: str) -> list[Job]:
    clean = question.strip().rstrip("?.!。？！")
    if match := re.fullmatch(r"(?i:(?:search (?:the )?web for|look up|research online) (.+))|(?:查找公开资料|搜索网页)[：: ]+(.+)", clean):
        if topic := public_topic(question, match[1] or match[2]):
            return [Job("general", "web_search", lambda ctx: general_report(ctx, topic), 80, search_calls=3, public_query=topic)]
    return []
