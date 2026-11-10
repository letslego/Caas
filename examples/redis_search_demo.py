"""Demo: local (or Redis) knowledge index with BM25 / keyword / semantic / hybrid."""
from __future__ import annotations

import os

from caas.context_service import ContextService
from caas.multiscope import Memory, Principal


def main() -> None:
    mem = Memory(":memory:")
    svc = ContextService(mem, redis_url=os.getenv("CAAS_REDIS_URL"))
    p = Principal("acme", "alice", frozenset({"platform"}))

    svc.ingest_document(
        p,
        "Orion runbook",
        "Orion durable memory uses PostgreSQL with pgvector for semantic recall "
        "and a BM25 lexical channel fused via reciprocal rank fusion.",
        "wiki",
    )
    svc.ingest_document(
        p,
        "Apollo timeline",
        "Apollo 11 launched from Kennedy Space Center on a Saturn V rocket.",
        "wiki",
    )

    for mode in ("bm25", "keyword", "semantic", "hybrid"):
        hits = svc.search_knowledge(p, "PostgreSQL pgvector Orion", mode=mode, limit=3)
        print(f"\nmode={mode}")
        for h in hits:
            print(f"  score={h['score']:.4f} title={h['title']!r} signals={h.get('signals')}")


if __name__ == "__main__":
    main()
