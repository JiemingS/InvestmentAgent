"""Evidence checks and deterministic presentation for synthesis."""

import re
from datetime import datetime

from ..evidence import EvidenceRegistry, numbers, origin
from ..models import AnswerItem, AnswerParagraph, AnswerSection, ChatResult, ToolActivity
from ..ollama import Ollama
from ..presentation import render_evidence
from .common import ResearchContext
from .portfolio import PORTFOLIO_ANALYSIS, PORTFOLIO_CHART
from .synthesis import Claim, SynthesisDraft, review_grounding

EVIDENCE_LABELS_ZH = {
    "Verified local holdings and transactions": "本地持仓与交易",
    "Market observations": "市场数据",
    "Official economic calendar": "经济日历与指标",
    "Web research sources": "公开研究来源",
    "Local date and time": "本地日期与时间",
    "Evidence limits": "证据限制",
}


WARNINGS_ZH = {
    "The latest synthesis produced no verified claims. The earlier analysis is shown.": "最新一轮未形成通过校验的结论，现呈现上一轮已校验的分析。",
    "Supplemental research stopped at the research round limit.": "补充研究已达到轮数上限。",
    "Supplemental research stopped at the turn deadline.": "补充研究已达到本轮时限。",
    "Supplemental research stopped at the search budget.": "补充研究已达到搜索次数上限。",
    "The local Supervisor could not review supplemental research.": "本地 Supervisor 未能完成补研评估。",
    "The turn deadline left insufficient time for model synthesis.": "本轮剩余时间不足以完成综合分析。",
    "News search unavailable. Checked matching entries in the local library.": "新闻搜索暂时不可用，已核查本地新闻库。",
    "No matching news evidence in the selected window.": "所选时间范围内没有找到符合条件的新闻证据。",
    "A full page was unavailable. Search evidence was retained.": "有来源的正文无法获取，已保留搜索摘要。",
    "Some of the analysis could not be verified against the available evidence.": "部分分析未能通过证据校验。",
    "Local synthesis was unavailable. The verified evidence is still shown.": "本地模型未能完成综合分析，以下保留已核实的资料。",
}


def validate_claims(
    claims: list[Claim], snapshot: list[dict], registry: EvidenceRegistry,
) -> tuple[list[Claim], list[dict]]:
    allowed = {record["id"]: record for record in snapshot}
    accepted = []
    feedback = []
    seen = set()
    for index, claim in enumerate(claims):
        ids = list(dict.fromkeys(claim.citations))
        text = re.sub(
            r"\s*\[(E[1-9]\d{0,2}(?:\s*,\s*E[1-9]\d{0,2})*)\](?!\s*\()",
            lambda match: "" if set(re.split(r"\s*,\s*", match[1])) <= set(ids) else match[0],
            claim.text,
        ).strip()
        content = f"{claim.heading or ''} {text}"
        reason = None
        if not text:
            reason = "Write a standalone paragraph with its references in citations."
        elif any(key not in allowed for key in ids):
            reason = "Use only evidence IDs in the supplied snapshot."
        elif not ids and claim.kind != "limitation":
            reason = "Cite evidence for the factual or analytical premises."
        elif claim.kind != "limitation" and any(
            allowed[key]["category"] == "news" and not allowed[key]["untrusted_excerpt"] for key in ids
        ):
            reason = "A headline alone cannot support a paragraph. Cite substantive evidence or describe the gap."
        elif claim.kind == "conflict" and len({origin(registry.sources[key]) for key in ids}) < 2:
            reason = "Describe a conflict only when supported by distinct sources."
        elif re.search(r"https?://|www\.|\]\s*\(|(?<![a-z0-9])E[1-9]\d{0,2}(?![a-z0-9])", content, re.I):
            reason = "Place references only in citations and remove links from the prose."
        else:
            cited = " ".join((allowed[key][field] or "") for key in ids
                             for field in ("title", "data", "as_of", "untrusted_excerpt"))
            if unsupported := sorted(numbers(content) - numbers(cited)):
                reason = f"Numerical values absent from cited evidence: {unsupported}. Use supported values or qualitative reasoning."
            elif text.casefold() in seen:
                reason = "Remove the repeated paragraph."
        if reason:
            feedback.append({"paragraph": index + 1, "issue": reason})
        else:
            seen.add(text.casefold())
            accepted.append(claim.model_copy(update={"text": text, "citations": ids}))
    return accepted, feedback


async def validate_draft(
    model: Ollama, draft: SynthesisDraft, snapshot: list[dict], registry: EvidenceRegistry,
) -> tuple[list[Claim], list[dict]]:
    accepted, feedback = validate_claims(draft.claims, snapshot, registry)
    if not any(claim.kind in ("inference", "scenario", "prediction", "recommendation") for claim in accepted):
        return accepted, feedback

    rejected = {item["paragraph"] for item in feedback}
    positions = [index for index in range(1, len(draft.claims) + 1) if index not in rejected]
    cited = {key for claim in accepted for key in claim.citations}
    payload = {
        "evidence": [record for record in snapshot if record["id"] in cited],
        "paragraphs": [{"paragraph": index, **claim.model_dump(mode="json")}
                       for index, claim in zip(positions, accepted, strict=True)],
    }
    review = await review_grounding(model, payload, positions)
    issues = {item.paragraph: item for item in review.issues if item.paragraph in positions}
    return (
        [claim for index, claim in zip(positions, accepted, strict=True) if index not in issues],
        [*feedback, *(issue.model_dump() for issue in issues.values())],
    )


def format_result(ctx: ResearchContext, *, claims: list[Claim], warnings: list[str],
                  activity: list[ToolActivity], started: datetime, model: str,
                  snapshot: list[dict], portfolio_groups: dict[str, list[str]], direct_answer: str | None = None) -> ChatResult:
    chinese = bool(re.search(r"[\u3400-\u9fff]", ctx.question))
    sections = []
    paragraphs = [AnswerParagraph(text=claim.text, heading=claim.heading, citations=claim.citations)
                  for claim in claims]
    used = set()
    has_grounded_answer = any(paragraph.citations for paragraph in paragraphs)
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
            if group and not has_grounded_answer:
                used.update(group)
                sections.append(AnswerSection(title=label, items=[
                    AnswerItem(text=ctx.evidence[key].text, citations=[key]) for key in group
                ]))
    if not has_grounded_answer:
        sections.extend(render_evidence({key: item for key, item in ctx.evidence.items() if key not in used}))
        if chinese:
            for section in sections:
                section.title = EVIDENCE_LABELS_ZH.get(section.title, section.title)
    if any(source.stale for source in ctx.evidence.values()):
        warnings = [*warnings, ("部分来源已过期，请以所标注的时间为准。" if chinese
                              else "Some evidence is stale. Check the cited source timestamps.")]
    if chinese:
        warnings = [WARNINGS_ZH.get(warning, warning) for warning in warnings]
    return ChatResult(
        model=model, started_at=started, completed_at=ctx.now(),
        status=("partial" if warnings else "complete") if paragraphs or sections or direct_answer else "unavailable",
        mode="direct" if direct_answer else "hybrid" if claims else "tool", direct_answer=direct_answer, paragraphs=paragraphs,
        sections=sections,
        sources=list(ctx.evidence.values()), activity=activity,
        warnings=list(dict.fromkeys(warnings)), synthesis_input=snapshot, portfolio_chart=ctx.chart if ctx.chart and any(point.market_value is not None for point in ctx.chart.points) else None,
    )
