"""Request-local evidence registration and citation validation."""

import re
from itertools import zip_longest
from collections.abc import Iterable

from ..research.mcp_research import _identity
from .models import Evidence


def numbers(text: str) -> set[str]:
    # Alphanumeric identifiers such as QQQM and 2Y are not loose numeric claims.
    return {token.replace(",", "").lstrip("+") for token in
            re.findall(r"(?<![A-Za-z0-9])[-+]?\d[\d,]*(?:\.\d+)?%?(?![A-Za-z0-9])", text)}


def origin(source: Evidence) -> str:
    url = source.fetched_url or source.url
    return _identity(url) if url else f"{source.kind}:{source.title}"


class EvidenceRegistry:
    def __init__(self):
        self.sources: dict[str, Evidence] = {}
        self.provenance: dict[str, set[str]] = {}
        self._keys: dict[tuple, str] = {}

    def register(self, evidence: Iterable[Evidence], agent: str) -> dict[str, str]:
        ids: dict[str, str] = {}
        for source in evidence:
            # Adapters register parent evidence before derived observations.
            parents = tuple(dict.fromkeys(ids[key] for key in source.derived_from))
            key = (source.kind, origin(source), source.text, source.observed_at, source.stale,
                   source.excerpt, source.search_excerpt, source.fetch_error, parents)
            existing = self._keys.get(key)
            if existing is None:
                existing = f"E{len(self.sources) + 1}"
                self._keys[key] = existing
                self.sources[existing] = source.model_copy(update={"id": existing, "derived_from": list(parents)})
                self.provenance[existing] = set()
            self.provenance[existing].add(agent)
            ids[source.id] = existing
        return ids

    def snapshot(self, groups: Iterable[list[str]]) -> list[dict]:
        # Give each research task a chance to supply evidence before filling the remaining slots.
        groups = [group for group in groups if group]
        ordered = dict.fromkeys(key for row in zip_longest(*groups) for key in row if key is not None)
        records = []
        for key in list(ordered)[:12]:
            source = self.sources[key]
            records.append({
                "id": key, "category": source.kind, "agents": sorted(self.provenance[key]),
                "title": source.title[:160], "data": source.text[:600],
                "as_of": source.observed_at.isoformat() if source.observed_at else None,
                "retrieved": source.retrieved_at.isoformat(), "stale": source.stale,
                "excerpt_origin": ("Fetched evidence" if source.fetched_at else "Provider excerpt") if source.excerpt else None,
                "untrusted_excerpt": (source.excerpt or "")[:530],
            })
        return records
