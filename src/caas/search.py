"""Hybrid searchable index: BM25, keyword, and semantic (vector) retrieval.

Provides an in-process index used as the default knowledge projection and as the
scoring engine behind Redis Search when RediSearch is unavailable. Modes:

- ``bm25`` — Okapi BM25 over tokenized text (title weighted higher than body)
- ``keyword`` — exact token / phrase coverage (boolean-ish lexical match)
- ``semantic`` — cosine similarity over embeddings (HNSW when Redis-backed)
- ``hybrid`` — Reciprocal Rank Fusion (RRF) of the three ranked lists
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Protocol

from .embeddings import Embedder, HashingEmbedder

TOKEN = re.compile(r"[a-z0-9_]+", re.I)

SEARCH_MODES = frozenset({"hybrid", "bm25", "keyword", "semantic"})


def tokenize(text: str) -> list[str]:
    return TOKEN.findall(text.casefold())


def chunk_text(text: str, size: int = 800, overlap: int = 100) -> list[str]:
    text = text.strip()
    if not text:
        return []
    if len(text) <= size:
        return [text]
    parts = []
    i = 0
    while i < len(text):
        parts.append(text[i : i + size])
        i += max(1, size - overlap)
    return parts


# Alias kept for knowledge mixin imports
chunk_text_compat = chunk_text


@dataclass
class SearchDocument:
    id: str
    document_id: str
    tenant: str
    title: str
    content: str
    source: str
    visibility: str
    owner: str | None
    ordinal: int
    embedding: list[float] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class SearchHit:
    id: str
    document_id: str
    title: str
    source: str
    ordinal: int
    content: str
    score: float
    mode: str
    signals: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        out = {
            "id": self.id,
            "document_id": self.document_id,
            "title": self.title,
            "source": self.source,
            "ordinal": self.ordinal,
            "content": self.content,
            "score": round(self.score, 6),
            "mode": self.mode,
        }
        if self.signals:
            out["signals"] = {k: round(v, 6) for k, v in self.signals.items()}
        return out


class SearchIndex(Protocol):
    def upsert(self, doc: SearchDocument) -> None: ...

    def delete(self, doc_id: str) -> None: ...

    def search(
        self,
        tenant: str,
        query: str,
        *,
        mode: str = "hybrid",
        limit: int = 8,
        subject: str | None = None,
    ) -> list[SearchHit]: ...


def _visible(doc: SearchDocument, subject: str | None) -> bool:
    if doc.visibility != "restricted":
        return True
    return subject is not None and doc.owner in {None, subject}


def bm25_score(
    query_tf: Counter[str],
    doc_tf: Counter[str],
    df: Counter[str],
    n_docs: int,
    doc_len: int,
    avgdl: float,
    *,
    k1: float = 1.2,
    b: float = 0.75,
) -> float:
    """Okapi BM25 for one document."""
    if not query_tf or doc_len <= 0 or n_docs <= 0:
        return 0.0
    score = 0.0
    for term, qf in query_tf.items():
        f = doc_tf.get(term, 0)
        if f <= 0:
            continue
        # Robertson–Sparck Jones IDF
        n_q = df.get(term, 0)
        idf = math.log(1.0 + (n_docs - n_q + 0.5) / (n_q + 0.5))
        denom = f + k1 * (1.0 - b + b * (doc_len / max(avgdl, 1e-9)))
        score += qf * idf * ((f * (k1 + 1.0)) / denom)
    return score


def keyword_score(query_tokens: list[str], doc_tokens: list[str]) -> float:
    """Exact-token coverage with phrase bonus.

    Requires every distinct query token to appear; score is coverage fraction
    plus a bonus when the query token sequence occurs contiguously.
    """
    if not query_tokens:
        return 0.0
    qset = list(dict.fromkeys(query_tokens))
    dset = set(doc_tokens)
    if not all(t in dset for t in qset):
        return 0.0
    coverage = sum(1 for t in qset if t in dset) / len(qset)
    phrase = 0.0
    if len(query_tokens) >= 2:
        window = " ".join(query_tokens)
        hay = " ".join(doc_tokens)
        if window in hay:
            phrase = 0.5
    # Term frequency boost for matched keywords
    tf = Counter(doc_tokens)
    tf_boost = sum(min(tf[t], 5) for t in qset) / (5.0 * len(qset))
    return coverage + phrase + 0.25 * tf_boost


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


def rrf_fuse(
    rankings: dict[str, list[tuple[str, float]]],
    *,
    k: int = 60,
) -> list[tuple[str, float, dict[str, float]]]:
    """Reciprocal Rank Fusion across named ranked lists.

    Returns ``(doc_id, fused_score, per_signal_raw_scores)``.
    """
    fused: dict[str, float] = {}
    signals: dict[str, dict[str, float]] = {}
    for name, ranked in rankings.items():
        for rank, (doc_id, raw) in enumerate(ranked, start=1):
            fused[doc_id] = fused.get(doc_id, 0.0) + 1.0 / (k + rank)
            signals.setdefault(doc_id, {})[name] = raw
    ordered = sorted(fused.items(), key=lambda kv: kv[1], reverse=True)
    return [(doc_id, score, signals.get(doc_id, {})) for doc_id, score in ordered]


class LocalSearchIndex:
    """In-process inverted + vector index (BM25 / keyword / semantic / hybrid)."""

    def __init__(self, embedder: Embedder | None = None):
        self.embedder = embedder or HashingEmbedder()
        self._docs: dict[str, SearchDocument] = {}

    def upsert(self, doc: SearchDocument) -> None:
        if not doc.embedding:
            text = f"{doc.title}\n{doc.content}"
            doc.embedding = self.embedder.embed([text])[0]
        self._docs[doc.id] = doc

    def delete(self, doc_id: str) -> None:
        self._docs.pop(doc_id, None)

    def clear(self) -> None:
        self._docs.clear()

    def search(
        self,
        tenant: str,
        query: str,
        *,
        mode: str = "hybrid",
        limit: int = 8,
        subject: str | None = None,
    ) -> list[SearchHit]:
        if mode not in SEARCH_MODES:
            raise ValueError(f"mode must be one of {sorted(SEARCH_MODES)}")
        if not 1 <= limit <= 50:
            raise ValueError("limit out of range")
        q_tokens = tokenize(query)
        if mode != "semantic" and not q_tokens:
            return []

        candidates = [
            d
            for d in self._docs.values()
            if d.tenant == tenant and _visible(d, subject)
        ]
        if not candidates:
            return []

        # Title tokens get a synthetic weight by concatenating title twice into BM25 field.
        doc_body_tokens: dict[str, list[str]] = {}
        doc_title_tokens: dict[str, list[str]] = {}
        for d in candidates:
            doc_title_tokens[d.id] = tokenize(d.title)
            doc_body_tokens[d.id] = tokenize(d.content)

        rankings: dict[str, list[tuple[str, float]]] = {}

        if mode in ("hybrid", "bm25"):
            rankings["bm25"] = self._rank_bm25(
                q_tokens, candidates, doc_title_tokens, doc_body_tokens
            )
        if mode in ("hybrid", "keyword"):
            rankings["keyword"] = self._rank_keyword(
                q_tokens, candidates, doc_title_tokens, doc_body_tokens
            )
        if mode in ("hybrid", "semantic"):
            rankings["semantic"] = self._rank_semantic(query, candidates)

        if mode != "hybrid":
            ranked = rankings[mode]
            by_id = {d.id: d for d in candidates}
            hits: list[SearchHit] = []
            for doc_id, score in ranked[:limit]:
                if score <= 0:
                    continue
                d = by_id[doc_id]
                hits.append(
                    SearchHit(
                        id=d.id,
                        document_id=d.document_id,
                        title=d.title,
                        source=d.source,
                        ordinal=d.ordinal,
                        content=d.content,
                        score=score,
                        mode=mode,
                        signals={mode: score},
                    )
                )
            return hits

        fused = rrf_fuse(rankings)
        by_id = {d.id: d for d in candidates}
        hits = []
        for doc_id, score, signals in fused[:limit]:
            if score <= 0:
                continue
            d = by_id[doc_id]
            hits.append(
                SearchHit(
                    id=d.id,
                    document_id=d.document_id,
                    title=d.title,
                    source=d.source,
                    ordinal=d.ordinal,
                    content=d.content,
                    score=score,
                    mode="hybrid",
                    signals=signals,
                )
            )
        return hits

    def _rank_bm25(
        self,
        q_tokens: list[str],
        candidates: list[SearchDocument],
        title_toks: dict[str, list[str]],
        body_toks: dict[str, list[str]],
    ) -> list[tuple[str, float]]:
        # Weighted field: title tokens counted 2x in the bag-of-words
        bags: dict[str, list[str]] = {}
        for d in candidates:
            bags[d.id] = title_toks[d.id] * 2 + body_toks[d.id]
        df: Counter[str] = Counter()
        lengths: dict[str, int] = {}
        tfs: dict[str, Counter[str]] = {}
        for did, toks in bags.items():
            tfs[did] = Counter(toks)
            lengths[did] = len(toks)
            for t in set(toks):
                df[t] += 1
        n = len(candidates)
        avgdl = (sum(lengths.values()) / n) if n else 0.0
        q_tf = Counter(q_tokens)
        scored = []
        for d in candidates:
            s = bm25_score(q_tf, tfs[d.id], df, n, lengths[d.id], avgdl)
            if s > 0:
                scored.append((d.id, s))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored

    def _rank_keyword(
        self,
        q_tokens: list[str],
        candidates: list[SearchDocument],
        title_toks: dict[str, list[str]],
        body_toks: dict[str, list[str]],
    ) -> list[tuple[str, float]]:
        scored = []
        for d in candidates:
            # Prefer title matches via concatenated field with title first
            field = title_toks[d.id] + body_toks[d.id]
            s = keyword_score(q_tokens, field)
            if s > 0:
                scored.append((d.id, s))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored

    def _rank_semantic(
        self, query: str, candidates: list[SearchDocument]
    ) -> list[tuple[str, float]]:
        qvec = self.embedder.embed([query])[0]
        scored = []
        for d in candidates:
            emb = d.embedding or self.embedder.embed([f"{d.title}\n{d.content}"])[0]
            s = cosine(qvec, emb)
            if s > 0:
                scored.append((d.id, s))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored
