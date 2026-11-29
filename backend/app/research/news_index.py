"""Bounded local retrieval for public articles discovered by ResearchService."""

import asyncio
from collections import OrderedDict
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
import math
import os
import re

from pydantic import BaseModel

from ..agent.ollama import Ollama, OllamaError
from ..db import connect
from ..gateway import GATEWAY, GatewayDenied, public_query
from ..observability import note_cache
from .article_summary import ArticleSummary, _paragraphs, summarize_page
from .feeds import read_feeds
from .mcp_research import FetchedPage, ResearchError, _identity, public_url
from .models import Article
from .research_service import FETCH_TTL, ResearchService

CHUNK_VERSION = "4"
MARKET_REFERENCES = (
    re.compile(r"s\s*&\s*p\s*500|标普\s*500", re.I),
    re.compile(r"dow jones|the dow\b|道琼斯|道指", re.I),
    re.compile(r"nasdaq|纳斯达克|纳指", re.I),
)


def has_market_breadth(text: str) -> bool:
    return sum(bool(pattern.search(text)) for pattern in MARKET_REFERENCES) >= 2


def document_fingerprint(chunks: list[str], partial: bool) -> str:
    return CHUNK_VERSION + ":" + sha256(json.dumps([partial, chunks], ensure_ascii=False).encode()).hexdigest()

SUMMARY_VERSION = "5"
WORDS = re.compile(r"\w+", re.UNICODE)
SENTENCE_BOUNDARY = re.compile(r"[.!?](?=\s)|[。！？]")


class NewsFinding(BaseModel):
    article: Article
    level: str
    excerpts: list[str]
    summary: ArticleSummary | None = None
    checked_at: datetime | None = None
    fetched_url: str | None = None
    stale: bool = False
    warning: str | None = None


def lexical_score(terms: set[str], text: str) -> int:
    return len(terms.intersection(WORDS.findall(text.casefold())))


def chunks_from_page(page: FetchedPage) -> tuple[list[str], bool]:
    paragraphs, partial = _paragraphs(page)
    chunks = []
    for paragraph in paragraphs:
        remaining = paragraph
        while len(remaining) > 850:
            window = remaining[:850]
            cut = max((m.end() for m in SENTENCE_BOUNDARY.finditer(window)), default=0)
            if cut < 400:
                cut = window.rfind(" ")
            if cut < 400:
                cut = len(window)
            chunks.append(remaining[:cut])
            remaining = remaining[cut:].lstrip()
        if remaining:
            if chunks and len(chunks[-1]) + len(remaining) + 2 <= 850:
                chunks[-1] += "\n\n" + remaining
            else:
                chunks.append(remaining)
    return chunks[:48], partial or len(chunks) > 48


def similarity(left: list[float], right: list[float]) -> float:
    if len(left) != len(right):
        return 0
    norm = math.hypot(*left) * math.hypot(*right)
    return sum(x * y for x, y in zip(left, right, strict=True)) / norm if norm else 0


class NewsIndex:
    def __init__(self, research: ResearchService, model: Ollama):
        self.research = research
        self.model = model
        self.lock = asyncio.Lock()
        self.feed_lock = asyncio.Lock()
        self.query_vectors: OrderedDict[tuple[str, str], list[float]] = OrderedDict()
        configured = os.getenv("INVESTMENT_NEWS_FEEDS", "").split(",")
        self.feed_urls = list(dict.fromkeys(url for value in configured if (url := public_url(value.strip()))))[:2]
        self.feeds_checked: datetime | None = None

    async def refresh_feeds(self) -> bool:
        if not self.feed_urls:
            return False
        async with self.feed_lock:
            now = self.research.clock()
            if self.feeds_checked and now - self.feeds_checked < timedelta(minutes=30):
                note_cache("news_feeds", "hit", checked_at=self.feeds_checked,
                           expires_at=self.feeds_checked + timedelta(minutes=30))
                return False
            articles, partial = await read_feeds(self.feed_urls, now)
            self.research.remember_feed_articles(articles)
            if not partial:
                self.feeds_checked = now
            note_cache("news_feeds", "mixed" if partial and articles else "unavailable" if partial else "refreshed",
                       checked_at=now, expires_at=None if partial else now + timedelta(minutes=30),
                       error_code="feed_unavailable" if partial else None)
            return partial

    async def find(self, query: str, days: int, *, publisher: str | None = None,
                   broad_market: bool = False) -> tuple[list[NewsFinding], list[str]]:
        try:
            query = public_query(query)
        except GatewayDenied:
            return [], ["News retrieval requires a public topic."]
        terms = set(WORDS.findall(query.casefold()))
        feed_refresh = asyncio.create_task(self.refresh_feeds())
        try:
            try:
                search = await self.research.search(query, days, force=False)
                items, stale = search.articles, search.is_stale
                warnings = [search.warning] if search.warning else []
            except ResearchError:
                items, stale = [], True
                warnings = ["News search unavailable. Checked matching entries in the local library."]
            if await feed_refresh:
                warnings.append("At least one configured news feed was unavailable.")
        finally:
            if not feed_refresh.done():
                feed_refresh.cancel()
                await asyncio.gather(feed_refresh, return_exceptions=True)
        cutoff = self.research.clock().date() - timedelta(days=days)
        recent = [
            item for item in self.research.recent(30)
            if (item.published_date or (item.published_at.date() if item.published_at else None) or date.min) >= cutoff
        ]
        discovered = {item.id for item in items}
        candidates = {item.id: item for item in items}
        candidates.update({item.id: item for item in recent if item.id not in candidates})
        if broad_market:
            today = self.research.clock().date()
            candidates = {key: article for key, article in candidates.items()
                          if cutoff <= (article.published_date or
                                        (article.published_at.date() if article.published_at else date.min)) <= today
                          and has_market_breadth(f"{article.title} {article.evidence}")}
        if publisher:
            candidates = {key: article for key, article in candidates.items()
                          if article.publisher.casefold() == publisher.casefold()}
        async with self.lock:
            needle = []
            if candidates:
                try:
                    needle = await self._query_vector(query)
                except (OllamaError, TimeoutError):
                    warnings.append("Local embeddings unavailable. News retrieval used keyword ranking.")
            ranked = self.rank(terms, list(candidates.values()), needle, discovered)
            findings = await asyncio.gather(*(
                self._finding(article, terms, needle, stale and article.id in discovered, evidence_only=True)
                if broad_market else self._finding(article, terms, needle, stale and article.id in discovered)
                for _, article in ranked[:2]
            ))
            if broad_market:
                findings = [item for item in findings if item.level in {"body", "partial body"}
                            and item.fetched_url and has_market_breadth(" ".join(item.excerpts))]
        unique = {}
        for finding in findings:
            key = _identity(finding.fetched_url or finding.article.url)
            unique.setdefault(key, finding)
        return list(unique.values()), warnings

    def rank(self, terms: set[str], candidates: list[Article], needle: list[float],
             discovered: set[str], *, publisher: str | None = None,
             published_since: date | None = None) -> list[tuple[float, Article]]:
        candidates = list({_identity(item.url): item for item in candidates
                           if (not publisher or item.publisher.casefold() == publisher.casefold())
                           and (not published_since or
                                (item.published_date or (item.published_at.date() if item.published_at else date.min))
                                >= published_since)}.values())
        indexed = self._semantic_scores([article.id for article in candidates], needle)
        ranked = []
        for item in candidates:
            lexical = lexical_score(terms, item.title + " " + item.evidence)
            semantic = indexed.get(item.id, 0.0)
            if item.id in discovered or lexical or semantic >= 0.38:
                ranked.append((semantic + min(2, lexical) * 0.18 + (0.35 if item.id in discovered else 0), item))
        return sorted(ranked, key=lambda pair: (-pair[0], pair[1].id))

    async def _query_vector(self, query: str) -> list[float]:
        key = (self.model.embedding_model, query)
        if key in self.query_vectors:
            self.query_vectors.move_to_end(key)
            note_cache("news_query_embedding", "hit")
            return self.query_vectors[key]
        async with asyncio.timeout(15):
            [needle] = await self.model.embed([query])
        self.query_vectors[key] = needle
        if len(self.query_vectors) > 64:
            self.query_vectors.popitem(last=False)
        note_cache("news_query_embedding", "refreshed")
        return needle

    def _semantic_scores(self, ids: list[str], needle: list[float]) -> dict[str, float]:
        if not ids or not needle:
            return {}
        # The candidate library is bounded by the provider result and recent feed cache.
        placeholders = ",".join("?" for _ in ids)
        with connect(self.research.database) as db:
            rows = db.execute(
                f"""SELECT article_id,vectors FROM news_documents WHERE article_id IN ({placeholders})
                    AND embedding_model=? AND fingerprint LIKE ? AND vectors IS NOT NULL""",
                (*ids, self.model.embedding_model, CHUNK_VERSION + ":%"),
            ).fetchall()
        return {row["article_id"]: max((similarity(needle, v) for v in json.loads(row["vectors"])), default=0)
                for row in rows}

    async def _finding(self, article: Article, terms: set[str], needle: list[float], stale: bool, *,
                       evidence_only: bool = False) -> NewsFinding:
        database = self.research.database
        now = self.research.clock()
        with connect(database) as db:
            row = db.execute("SELECT * FROM news_documents WHERE article_id = ?", (article.id,)).fetchone()
        chunks = json.loads(row["chunks"]) if row else []
        checked = datetime.fromisoformat(row["checked_at"]) if row else None
        url, partial, fingerprint = (row["url"], bool(row["partial"]), row["fingerprint"]) if row else ("", True, "")
        vectors = json.loads(row["vectors"]) if row and row["vectors"] and row["embedding_model"] == self.model.embedding_model else None
        if fingerprint != document_fingerprint(chunks, partial) or (
            url and _identity(url) != _identity(article.url)
        ):
            chunks, checked, url, partial, fingerprint, vectors = [], None, "", True, "", None
        previous_embeddings = dict(zip(chunks, vectors)) if vectors and len(vectors) == len(chunks) else {}
        reused_vectors = vectors
        warning = None
        needs_refresh = checked is None or now - checked >= FETCH_TTL or not fingerprint.startswith(CHUNK_VERSION + ":")
        if needs_refresh:
            try:
                page = await self.research.provider.fetch_body(article.url)
                fresh_chunks, fresh_partial = chunks_from_page(page)
                if not fresh_chunks:
                    raise ResearchError("No readable article body.")
                if _identity(page.url) != _identity(article.url):
                    raise ResearchError("The original article redirected to a different document.")
                digest = document_fingerprint(fresh_chunks, fresh_partial)
                if digest != fingerprint:
                    chunks, partial = fresh_chunks, fresh_partial
                    fingerprint, vectors, reused_vectors = digest, None, None
                checked, url = now, page.url
            except ResearchError:
                stale = stale or bool(chunks)
                warning = "Article body could not be refreshed."
        note_cache("news_document", "stale" if warning and chunks else "unavailable" if not chunks
                   else "refreshed" if needs_refresh else "hit", data_at=checked, checked_at=now if needs_refresh else checked,
                   expires_at=checked + FETCH_TTL if checked and not warning else None,
                   error_code="article_fetch_failed" if warning else None)
        if not chunks:
            excerpt = article.page_excerpt or article.evidence
            return NewsFinding(article=article, level="excerpt" if excerpt else "headline", stale=stale,
                               excerpts=[excerpt] if excerpt else [], checked_at=article.fetched_at, warning=warning)
        if vectors is not None and (len(vectors) != len(chunks) or
                                    (needle and any(len(vector) != len(needle) for vector in vectors))):
            vectors, reused_vectors = None, None
        if needle and vectors is None:
            try:
                async with asyncio.timeout(35):
                    known = {chunk: vector for chunk, vector in previous_embeddings.items() if len(vector) == len(needle)}
                    missing = list(dict.fromkeys(chunk for chunk in chunks if chunk not in known))
                    for offset in range(0, len(missing), 8):
                        batch = missing[offset:offset + 8]
                        known.update(zip(batch, await self.model.embed(batch), strict=True))
                    vectors = [known[chunk] for chunk in chunks]
            except (OllamaError, TimeoutError):
                vectors = None
                warning = warning or "Article embeddings unavailable. Used keyword ranking."
        note_cache("news_document_embedding", "hit" if reused_vectors else "refreshed" if vectors else "unavailable")
        assert checked is not None
        stored_vectors = json.dumps(vectors) if vectors else None
        stored_model = self.model.embedding_model if vectors else None
        if not vectors and row and fingerprint == row["fingerprint"] and row["embedding_model"] != self.model.embedding_model:
            stored_vectors, stored_model = row["vectors"], row["embedding_model"]
        with connect(database, write=True) as db:
            if row and row["fingerprint"] != fingerprint:
                db.execute("DELETE FROM news_digests WHERE article_id = ?", (article.id,))
            db.execute(
                """INSERT INTO news_documents VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(article_id) DO UPDATE SET fingerprint=excluded.fingerprint, url=excluded.url,
                   checked_at=excluded.checked_at, partial=excluded.partial, chunks=excluded.chunks,
                   embedding_model=excluded.embedding_model, vectors=excluded.vectors""",
                (article.id, fingerprint, url, checked.isoformat(), partial, json.dumps(chunks),
                 stored_model, stored_vectors),
            )
        indices = sorted(
            range(len(chunks)), reverse=True,
            key=lambda i: (similarity(needle, vectors[i]) + min(3, lexical_score(terms, chunks[i])) * 0.08
                           if needle and vectors else lexical_score(terms, chunks[i])),
        )[:3]
        excerpts = [chunks[i] for i in sorted(indices)]
        if evidence_only:
            return NewsFinding(article=article, level="partial body" if partial else "body",
                               excerpts=excerpts, checked_at=checked, fetched_url=url,
                               stale=stale, warning=warning)
        summary_key = sha256(json.dumps([SUMMARY_VERSION, self.model.model, fingerprint, partial, url, sorted(indices)]).encode()).hexdigest()
        with connect(database) as db:
            cached = db.execute("SELECT summary FROM news_digests WHERE article_id = ? AND cache_key = ?",
                                (article.id, summary_key)).fetchone()
        summary = ArticleSummary.model_validate_json(cached[0]) if cached else None
        if summary is None:
            try:
                with GATEWAY.actor("synthesis"):
                    async with asyncio.timeout(22):
                        summary = await summarize_page(
                            self.model, article.title, FetchedPage(url, "\n\n".join(excerpts), partial), extractive=True,
                        )
            except (ResearchError, TimeoutError):
                warning = warning or "Local summary unavailable. Showing retrieved evidence excerpts."
            else:
                with connect(database, write=True) as db:
                    db.execute("INSERT OR IGNORE INTO news_digests VALUES (?, ?, ?)",
                               (article.id, summary_key, summary.model_dump_json()))
                    db.execute(
                        """DELETE FROM news_digests WHERE article_id = ? AND rowid NOT IN
                           (SELECT rowid FROM news_digests WHERE article_id = ? ORDER BY rowid DESC LIMIT 8)""",
                        (article.id, article.id),
                    )
        return NewsFinding(article=article, level="partial body" if partial else "body", excerpts=excerpts,
                           summary=summary, checked_at=checked, fetched_url=url, stale=stale, warning=warning)
