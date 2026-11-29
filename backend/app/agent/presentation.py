from .models import AnswerItem, AnswerSection, Evidence

GROUPS = {
    "portfolio": "Verified local holdings and transactions",
    "market": "Market observations",
    "calendar": "Official economic calendar",
    "news": "Web research sources",
    "clock": "Local date and time",
}


def render_evidence(evidence: dict[str, Evidence]) -> list[AnswerSection]:
    sections = []
    for kind, title in GROUPS.items():
        items = [
            AnswerItem(
                text=(source.title + " · " if source.kind == "news" else "") + source.text,
                citations=list(dict.fromkeys([source.id, *source.derived_from])),
            )
            for source in evidence.values() if source.kind == kind
        ][:12]
        if items:
            sections.append(AnswerSection(title=title, items=items))
    market_history = [item.id for item in evidence.values() if item.title.startswith("Yahoo Finance daily history")]
    if market_history and any(item.kind == "news" for item in evidence.values()):
        sections.append(AnswerSection(title="Evidence limits", items=[AnswerItem(
            text="Closing prices and contemporaneous news do not establish why an individual ETF moved.",
            citations=market_history[:4],
        )]))
    return sections
