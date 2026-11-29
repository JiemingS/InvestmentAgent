import re

from ..tools import ToolResult
from .common import Job, ResearchContext, public_topic


async def news_report(ctx: ResearchContext, topic: str, *, broad_market: bool = False,
                      discovery_query: str | None = None) -> ToolResult:
    assert ctx.news is not None
    findings, warnings = (await ctx.news.find(discovery_query or topic, 8, broad_market=True)
                          if broad_market else await ctx.news.find(topic, 30))
    sources = []
    for finding in findings:
        article = finding.article
        published = article.published_at or article.published_date
        points = finding.summary.points if finding.summary else []
        notes = " ".join(point.text for point in points)
        if not notes:
            notes = ("已取得原文证据，可用于综合；未生成单篇摘要。" if re.search(r"[\u3400-\u9fff]", ctx.question)
                     else "Available source evidence is attached for synthesis.")
        supporting = " ".join(point.quote for point in points) if points else " ".join(finding.excerpts)
        sources.append(ctx.add(
            "news", article.title,
            f"{article.publisher} · Published {published or 'unknown'} · Evidence level: {finding.level}. {notes}",
            url=article.url, observed_at=article.published_at, retrieved_at=article.retrieved_at,
            fetched_at=finding.checked_at, fetched_url=finding.fetched_url, stale=finding.stale,
            excerpt=supporting[:1200] or None, search_excerpt=article.evidence or None,
        ))
        if finding.warning and not (supporting and finding.warning.startswith("Local summary unavailable.")):
            warnings.append(finding.warning)
    if not sources:
        warnings.append("No matching news evidence in the selected window.")
    return ToolResult(sources, warnings=warnings)


def news_plan(question: str) -> list[Job]:
    clean = question.strip().rstrip("?.!。？！")
    match = re.fullmatch(
        r"(?i:(?:(?:find|show|search for|summarize) )?(?:latest |recent )?(?:news|headlines) (?:about|on|for) (.+))"
        r"|(?:查询|搜索|总结)(.+?)(?:的)?(?:最新)?新闻", clean,
    )
    if match and (topic := public_topic(question, match[1] or match[2])):
        return [Job("news", "research_news", lambda ctx: news_report(ctx, topic), 110, search_calls=5, public_query=topic)]
    return []
