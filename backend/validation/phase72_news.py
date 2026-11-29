"""Run with the backend environment and local Ollama. Uses an isolated database."""
import asyncio
from datetime import UTC, date, datetime
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.gateway import GATEWAY
from app.main import create_app
from app.research.models import Article
from app.research.news_index import WORDS

# Binary labels assigned by reviewing publisher pages before running retrieval.
DOCUMENTS = [
    ("cpi", "2025年10月份居民消费价格指数", "NBS", "2025-11-09", "https://www.stats.gov.cn/sj/zxfbhjd/202511/t20251109_1961826.html"),
    ("crew", "神舟二十一号航天员乘组确定", "Xinhua", "2025-10-30", "https://www.news.cn/20251030/91313dd37dce453da72c6f87413ad66f/c.html"),
    ("ecb", "ECB June 2025 monetary policy decisions", "ECB", "2025-06-05", "https://www.ecb.europa.eu/press/pr/date/2025/html/ecb.mp250605~3b5f67d007.en.html"),
    ("fed", "Federal Reserve September policy statement", "Federal Reserve", "2025-09-17", "https://www.federalreserve.gov/newsevents/pressreleases/monetary20250917a.htm"),
    ("ai", "AI diffusion and chip export controls", "BIS", "2025-05-13", "https://media.bis.gov/press-release/department-commerce-announces-rescission-biden-era-artificial-intelligence-diffusion-rule-strengthens"),
    ("health", "World malaria report", "WHO", "2025-12-04", "https://www.who.int/teams/global-Malaria-programme/reports/world-Malaria-report-2025"),
    ("space", "ISS crop research and resupply", "NASA", None, "https://science.nasa.gov/science-research/biological-physical-sciences/nasas-ng-25-mission-to-launch-pioneering-space-crops-research/"),
    ("apple", "Apple reports fourth quarter results", "Apple", "2025-10-30", "https://www.apple.com/newsroom/2025/10/apple-reports-fourth-quarter-results/"),
    ("nvidia", "NVIDIA Debuts Nemotron 3 Family of Open Models", "NVIDIA", "2025-12-15", "https://nvidianews.nvidia.com/news/nvidia-debuts-nemotron-3-family-of-open-models/"),
]
QUERIES = [
    ("zh-zh", "\u4e2d\u56fd2025\u5e7410\u6708\u5c45\u6c11\u6d88\u8d39\u4ef7\u683c\u6307\u6570", {"cpi"}),
    ("zh-zh", "\u795e\u821f\u4e8c\u5341\u4e00\u53f7\u822a\u5929\u5458\u4e58\u7ec4", {"crew"}),
    ("en-zh", "China's Shenzhou 21 astronaut crew announcement", {"crew"}),
    ("en-zh", "China October 2025 consumer price inflation", {"cpi"}),
    ("zh-en", "\u6b27\u6d32\u592e\u884c2025\u5e746\u6708\u964d\u606f", {"ecb"}),
    ("zh-en", "\u7f8e\u56fdAI\u82af\u7247\u51fa\u53e3\u7ba1\u5236\u653f\u7b56", {"ai"}),
    ("en-en", "WHO annual report on malaria control and elimination", {"health"}),
    ("en-en", "September 2025 Federal Reserve interest rate decision", {"fed"}),
    ("en-en", "NASA space crop system launch to ISS", {"space"}),
    ("en-en", "Apple 2025 fourth quarter earnings and services revenue", {"apple"}),
    ("zh-en", "\u82f1\u4f1f\u8fbeNemotron 3\u5f00\u653e\u6a21\u578b\u7cfb\u5217", {"nvidia"}),
    ("cross-topic", "Official central bank policy interest rates", {"fed", "ecb"}),
]


async def main():
    os.environ.update(INVESTMENT_BACKGROUND_ENABLED="0")
    with TemporaryDirectory() as tmp:
        app = create_app(Path(tmp) / "portfolio.sqlite3")
        async with app.router.lifespan_context(app):
            index = app.state.news_index
            assert index is not None
            now = datetime.now(UTC)
            articles = [Article(id=key, title=title, publisher=publisher, url=url, evidence="",
                                published_date=date.fromisoformat(day) if day else None, retrieved_at=now)
                        for key, title, publisher, day, url in DOCUMENTS]
            index.research.remember_feed_articles(articles)
            indexed = []
            with GATEWAY.actor("news"):
                for article in articles:
                    needle = await index._query_vector(article.title)
                    finding = await index._finding(article, set(WORDS.findall(article.title.lower())), needle, False)
                    stored = bool(index._semantic_scores([article.id], needle))
                    if stored:
                        indexed.append(article)
                    print(json.dumps({"document": article.id, "indexed": stored, "level": finding.level,
                                      "points": len(finding.summary.points) if finding.summary else 0,
                                      "warning": finding.warning}), flush=True)
            if cpi := next((item for item in indexed if item.id == "cpi"), None):
                needle = await index._query_vector(cpi.title)
                alias = cpi.model_copy(update={"url": cpi.url + "?utm_source=duplicate"})
                scope = set(WORDS.findall(cpi.title.lower()))
                for cutoff in (date(2025, 11, 1), date(2025, 12, 1)):
                    ranked = index.rank(scope, [*indexed, alias], needle, set(), publisher="NBS", published_since=cutoff)
                    print(json.dumps({"filter_since": cutoff.isoformat(), "publisher": "NBS",
                                      "ranked_with_duplicate": [item.id for _, item in ranked]}), flush=True)
            metrics = []
            for direction, query, relevant in QUERIES:
                needle = await index._query_vector(query)
                ranked = [article.id for _, article in index.rank(set(WORDS.findall(query.lower())), indexed, needle, set())]
                hit = sum(key in relevant for key in ranked[:3])
                row = (hit / len(relevant), hit / 3, next((1 / i for i, key in enumerate(ranked, 1) if key in relevant), 0))
                metrics.append(row)
                print(json.dumps({"direction": direction, "ranked": ranked, "relevant": sorted(relevant),
                                  "recall_at_3": row[0], "precision_at_3": row[1], "rr": row[2]}), flush=True)
            recent = len(index.model.inference.samples)
            results = await asyncio.gather(
                index.model.chat([{"role": "user", "content": "Briefly define an index."}]),
                index._query_vector("Bilingual document retrieval validation"),
                return_exceptions=True,
            )
            print(json.dumps({"gemma_embedding_success": [not isinstance(result, Exception) for result in results],
                              "queue_wait_and_execution_ms": list(index.model.inference.samples)[recent:]}), flush=True)
            print(json.dumps({"means": [sum(col) / len(metrics) for col in zip(*metrics)]}), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
