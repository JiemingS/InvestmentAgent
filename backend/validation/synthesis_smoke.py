"""Exercise local model synthesis with fixed evidence. Run from backend with python -m validation.synthesis_smoke."""

import asyncio
from datetime import datetime, timezone

from app.agent.agents.final_output import validate_draft
from app.agent.agents.synthesis import analyze
from app.agent.evidence import EvidenceRegistry
from app.agent.models import Evidence
from app.agent.ollama import Ollama, OllamaError
from app.gateway import GATEWAY


async def main():
    now = datetime.now(timezone.utc)
    registry = EvidenceRegistry()
    sources = registry.register([
        Evidence(id="E1", kind="market", title="Simulated index closes", retrieved_at=now,
                 text="Last completed week the broad index gained 3% and the growth index gained 6%."),
        Evidence(id="E2", kind="portfolio", title="Simulated allocation", retrieved_at=now,
                 text=("The investor holds 70% in growth equities and needs cash for an upcoming purchase. "
                       "The holdings' actual returns, realized or unrealized gains, and available cash "
                       "are unknown.")),
        Evidence(id="E3", kind="calendar", title="Simulated inflation release", retrieved_at=now,
                 text="The next inflation report is due next week. Its outcome is unknown."),
    ], "smoke")
    snapshot = registry.snapshot([list(sources.values())])
    cases = [
        ("observation", "模拟数据中，上个完整交易周宽基指数涨了多少？", snapshot),
        ("inference", "结合模拟市场和组合，分析两类指数的表现对组合风险意味着什么。区分已知与推断。", snapshot),
        ("recommendation", "基于模拟组合和近期购置目标，你建议我现在怎么做？", snapshot),
        ("prediction", "根据模拟证据预测下个交易周的成长股走势，给出方向和失效条件。", snapshot),
        ("limitation", "模拟组合的全部持仓成本是多少？", []),
    ]
    model = Ollama()
    failures = []
    for expected, question, evidence in cases:
        try:
            inputs = (model, question, [], evidence, {}, [], {})
            with GATEWAY.actor("synthesis"):
                draft = await analyze(*inputs)
            with GATEWAY.actor("final_output"):
                claims, feedback = await validate_draft(model, draft, evidence, registry)
            for _ in range(2):
                if not feedback:
                    break
                with GATEWAY.actor("synthesis"):
                    draft = await analyze(*inputs, previous=draft, feedback=feedback)
                with GATEWAY.actor("final_output"):
                    claims, feedback = await validate_draft(model, draft, evidence, registry)
            print(expected, [(claim.kind, claim.text, claim.citations) for claim in claims], feedback, flush=True)
            text = "\n".join(claim.text for claim in claims)
            unsupported_assertions = (
                "获得了显著的超额收益", "锁定近期 6% 的涨幅", "资产处于高点",
                "您无法直接通过现有现金满足该需求",
            )
            if feedback or expected not in {claim.kind for claim in claims} or any(
                phrase in text for phrase in unsupported_assertions
            ):
                failures.append(expected)
        except (OllamaError, TimeoutError, ValueError) as error:
            print(f"{expected}: {error}", flush=True)
            failures.append(expected)
    if failures:
        raise SystemExit(f"Failed: {', '.join(failures)}")


if __name__ == "__main__":
    asyncio.run(main())
