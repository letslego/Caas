"""BM25 / keyword / semantic / hybrid knowledge search."""
from __future__ import annotations

from caas.context_service import ContextService
from caas.embeddings import HashingEmbedder
from caas.multiscope import Memory, Principal
from caas.search import LocalSearchIndex, SearchDocument, bm25_score, keyword_score, rrf_fuse
from collections import Counter


def test_bm25_prefers_term_rich_doc():
    q = Counter(["apollo"])
    df = Counter({"apollo": 2})
    rich = bm25_score(q, Counter({"apollo": 5, "x": 1}), df, 2, 6, 6.0)
    poor = bm25_score(q, Counter({"apollo": 1, "y": 5}), df, 2, 6, 6.0)
    assert rich > poor > 0


def test_keyword_requires_all_tokens():
    assert keyword_score(["apollo", "launch"], ["apollo", "rocket", "launch"]) > 0
    assert keyword_score(["apollo", "launch"], ["apollo", "rocket"]) == 0


def test_keyword_phrase_bonus():
    base = keyword_score(["orion", "postgres"], ["orion", "uses", "postgres"])
    phrase = keyword_score(["orion", "postgres"], ["orion", "postgres", "store"])
    assert phrase > base


def test_rrf_fuse_merges_lists():
    fused = rrf_fuse(
        {
            "bm25": [("a", 3.0), ("b", 1.0)],
            "semantic": [("b", 0.9), ("c", 0.5)],
        }
    )
    ids = [d for d, _, _ in fused]
    assert ids[0] in {"a", "b"}
    assert set(ids) == {"a", "b", "c"}


def test_local_index_modes():
    emb = HashingEmbedder(dim=64)
    idx = LocalSearchIndex(emb)
    docs = [
        ("1", "Apollo launch window", "The Apollo mission launches at dawn from pad 39A."),
        ("2", "Database notes", "Orion durable memory uses PostgreSQL with pgvector."),
        ("3", "Kitchen", "How to boil pasta in salted water."),
    ]
    for i, (did, title, content) in enumerate(docs):
        idx.upsert(
            SearchDocument(
                id=did,
                document_id="d" + did,
                tenant="acme",
                title=title,
                content=content,
                source="wiki",
                visibility="tenant",
                owner="alice",
                ordinal=0,
            )
        )

    bm25 = idx.search("acme", "Apollo launch", mode="bm25", limit=3)
    assert bm25 and bm25[0].id == "1"

    kw = idx.search("acme", "PostgreSQL pgvector", mode="keyword", limit=3)
    assert kw and kw[0].id == "2"

    sem = idx.search("acme", "Postgres vector database Orion", mode="semantic", limit=3)
    assert sem and any(h.id == "2" for h in sem)

    hybrid = idx.search("acme", "Apollo", mode="hybrid", limit=3)
    assert hybrid and hybrid[0].id == "1"
    assert "bm25" in hybrid[0].signals or hybrid[0].mode == "hybrid"


def test_knowledge_mixin_modes_via_context():
    mem = Memory(":memory:")
    svc = ContextService(mem)
    p = Principal("acme", "alice", frozenset({"platform"}))
    svc.ingest_document(
        p,
        "Runbook",
        "Orion durable memory uses PostgreSQL with pgvector embeddings for hybrid recall.",
        "wiki",
    )
    svc.ingest_document(
        p,
        "Recipes",
        "Chocolate cake needs flour sugar eggs and butter.",
        "wiki",
    )

    bm25 = svc.search_knowledge(p, "PostgreSQL pgvector Orion", mode="bm25")
    assert bm25
    top = bm25[0]["content"]
    assert "Orion" in top or "PostgreSQL" in top

    kw = svc.search_knowledge(p, "chocolate cake flour", mode="keyword")
    assert kw
    assert "cake" in kw[0]["content"].casefold()

    hybrid = svc.search_knowledge(p, "Orion pgvector", mode="hybrid")
    assert hybrid
    assert hybrid[0]["mode"] == "hybrid"

    # Restricted visibility ACL
    svc.ingest_document(
        p,
        "Secret",
        "classified apollo contingency",
        "hr",
        visibility="restricted",
    )
    other = Principal("acme", "bob")
    hits = svc.search_knowledge(other, "apollo contingency", mode="keyword")
    assert all(h["title"] != "Secret" for h in hits)
