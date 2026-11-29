"""Deterministic presentation of validated research and synthesis."""

import re
from datetime import datetime

from ..models import AnswerItem, AnswerSection, ChatResult, ToolActivity
from ..presentation import render_evidence
from .common import ResearchContext
from .synthesis import Claim
from .portfolio import PORTFOLIO_ANALYSIS, PORTFOLIO_CHART

CLAIM_LABELS = {
    "observation": ("Research findings", "研究发现"),
    "inference": ("Interpretation", "推断"),
    "conflict": ("Source disagreements", "来源分歧"),
    "scenario": ("Conditional scenarios", "条件情景"),
    "limitation": ("Limitations", "局限"),
}
EVIDENCE_LABELS_ZH = {
    "Verified local holdings and transactions": "本地持仓与交易",
    "Market observations": "市场数据",
    "Official economic calendar": "经济日历与指标",
    "Web research sources": "公开研究来源",
    "Local date and time": "本地日期与时间",
    "Evidence limits": "证据限制",
}


WARNINGS_ZH = {
    "News search unavailable. Checked matching entries in the local library.": "新闻搜索暂时不可用，已核查本地新闻库。",
    "No matching news evidence in the selected window.": "所选时间范围内没有找到符合条件的新闻证据。",
    "A full page was unavailable. Search evidence was retained.": "有来源的正文无法获取，已保留搜索摘要。",
    "Local synthesis was unavailable. The verified evidence is still shown.": "本地模型未能完成综合分析，以下保留已核实的资料。",
}


def format_result(ctx: ResearchContext, *, claims: list[Claim], warnings: list[str],
                  activity: list[ToolActivity], started: datetime, model: str,
                  snapshot: list[dict], portfolio_groups: dict[str, list[str]], direct_answer: str | None = None) -> ChatResult:
    chinese = bool(re.search(r"[\u3400-\u9fff]", ctx.question))
    sections = []
    for kind, titles in CLAIM_LABELS.items():
        items = [AnswerItem(text=claim.text, citations=claim.citations) for claim in claims if claim.kind == kind]
        if items:
            sections.append(AnswerSection(title=titles[int(chinese)], items=items))
    used = set()
    for tool, sources in portfolio_groups.items():
        if tool == PORTFOLIO_ANALYSIS:
            labels = ("投资组合概览", "各资产持仓与表现") if chinese else ("Portfolio overview", "Position performance")
            groups = (sources[:1], sources[1:])
            if not sources:
                warnings = [*warnings, "无法完成投资组合表现分析，当前估值未取得。" if chinese else
                            "Portfolio analysis could not be completed because current valuation was unavailable."]
        else:
            labels = ("区间投资表现" if chinese else "Period performance",)
            groups = (sources,)
            if not ctx.chart or not any(point.market_value is not None for point in ctx.chart.points):
                warnings = [*warnings, "无法绘制历史市值曲线，区间内暂无有效收盘估值。" if chinese else
                            "The market value chart is unavailable because no complete closing valuation was found."]
            elif PORTFOLIO_ANALYSIS in portfolio_groups and not ctx.chart.period:
                warnings = [*warnings, "区间首尾缺少完整估值，无法区分交易资金与区间表现。" if chinese else
                            "Missing period endpoints prevent the trade-cash adjustment."]
        for label, group in zip(labels, groups, strict=True):
            if group:
                used.update(group)
                sections.append(AnswerSection(title=label, items=[
                    AnswerItem(text=ctx.evidence[key].text, citations=[key]) for key in group
                ]))
    presentation_evidence = {key: item for key, item in ctx.evidence.items() if key not in used}
    evidence_sections = render_evidence(presentation_evidence)
    if claims:
        # Analysis is already above; original news excerpts remain accessible through citations.
        evidence_sections = [section for section in evidence_sections if section.title != "Web research sources"]
    if chinese:
        for section in evidence_sections:
            section.title = EVIDENCE_LABELS_ZH.get(section.title, section.title)
    sections.extend(evidence_sections)
    if any(source.stale for source in ctx.evidence.values()):
        warnings = [*warnings, ("部分来源已过期，请以所标注的时间为准。" if chinese
                              else "Some evidence is stale. Check the cited source timestamps.")]
    if chinese:
        warnings = [WARNINGS_ZH.get(warning, warning) for warning in warnings]
    return ChatResult(
        model=model, started_at=started, completed_at=ctx.now(),
        status=("partial" if warnings else "complete") if sections or direct_answer else "unavailable",
        mode="direct" if direct_answer else "hybrid" if claims else "tool", direct_answer=direct_answer, sections=sections,
        sources=list(ctx.evidence.values()), activity=activity,
        warnings=list(dict.fromkeys(warnings)), synthesis_input=snapshot, portfolio_chart=ctx.chart if ctx.chart and any(point.market_value is not None for point in ctx.chart.points) else None,
    )
