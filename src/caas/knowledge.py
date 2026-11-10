"""Knowledge plane: document ingest + hybrid BM25 / keyword / semantic search."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from .embeddings import Embedder, HashingEmbedder, default_embedder
from .multiscope import Principal
from .search import (
    SEARCH_MODES,
    LocalSearchIndex,
    SearchDocument,
    SearchIndex,
    chunk_text,
    tokenize,
)


def utc() -> str:
    return datetime.now(timezone.utc).isoformat()


class KnowledgeMixin:
    """Expects host to provide SQL layer helpers and optional ``search_index``."""

    search_index: SearchIndex
    embedder: Embedder

    def ingest_document(
        self,
        p: Principal,
        title: str,
        content: str,
        source: str,
        *,
        visibility: str = "tenant",
    ) -> dict[str, Any]:
        self.assert_writes_allowed(p)
        if visibility not in {"tenant", "restricted"}:
            raise ValueError("invalid visibility")
        if not title.strip() or not content.strip() or not source.strip():
            raise ValueError("title/content/source required")
        doc_id = uuid.uuid4().hex
        chunks = chunk_text(content)
        self._layer_execute(
            """INSERT INTO knowledge_documents(id, tenant, title, source, visibility, owner, created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (doc_id, p.tenant, title, source, visibility, p.subject, utc()),
        )
        embedder = getattr(self, "embedder", None) or default_embedder()
        index = getattr(self, "search_index", None)
        for i, ch in enumerate(chunks):
            cid = uuid.uuid4().hex
            self._layer_execute(
                """INSERT INTO knowledge_chunks(id, document_id, tenant, ordinal, content)
                   VALUES(?,?,?,?,?)""",
                (cid, doc_id, p.tenant, i, ch),
            )
            if index is not None:
                emb = embedder.embed([f"{title}\n{ch}"])[0]
                index.upsert(
                    SearchDocument(
                        id=cid,
                        document_id=doc_id,
                        tenant=p.tenant,
                        title=title,
                        content=ch,
                        source=source,
                        visibility=visibility,
                        owner=p.subject,
                        ordinal=i,
                        embedding=emb,
                    )
                )
        self._layer_commit()
        return {"id": doc_id, "title": title, "chunks": len(chunks), "source": source}

    def search_knowledge(
        self,
        p: Principal,
        query: str,
        *,
        limit: int = 8,
        mode: str = "hybrid",
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 50:
            raise ValueError("limit out of range")
        if mode not in SEARCH_MODES:
            raise ValueError(f"mode must be one of {sorted(SEARCH_MODES)}")
        if mode != "semantic" and not tokenize(query):
            return []

        index = getattr(self, "search_index", None)
        if index is not None:
            docs = getattr(index, "_docs", None)
            use_index = True
            if isinstance(docs, dict):
                use_index = any(d.tenant == p.tenant for d in docs.values())
                if not use_index and type(index).__name__ == "RedisSearchIndex":
                    use_index = True
            if use_index:
                hits = index.search(
                    p.tenant, query, mode=mode, limit=limit, subject=p.subject
                )
                if hits or type(index).__name__ == "RedisSearchIndex":
                    return [h.as_dict() for h in hits]

        return self._search_knowledge_sql(p, query, limit=limit, mode=mode)

    def _search_knowledge_sql(
        self,
        p: Principal,
        query: str,
        *,
        limit: int,
        mode: str,
    ) -> list[dict[str, Any]]:
        rows = self._layer_fetchall(
            """SELECT c.id, c.content, c.ordinal, d.id AS document_id, d.title, d.source, d.visibility, d.owner
               FROM knowledge_chunks c
               JOIN knowledge_documents d ON d.id = c.document_id
               WHERE c.tenant=?""",
            (p.tenant,),
        )
        embedder = getattr(self, "embedder", None) or HashingEmbedder()
        tmp = LocalSearchIndex(embedder)
        for r in rows:
            if r["visibility"] == "restricted" and r["owner"] not in {None, p.subject}:
                continue
            emb = embedder.embed([f"{r['title']}\n{r['content']}"])[0]
            tmp.upsert(
                SearchDocument(
                    id=r["id"],
                    document_id=r["document_id"],
                    tenant=p.tenant,
                    title=r["title"],
                    content=r["content"],
                    source=r["source"],
                    visibility=r["visibility"],
                    owner=r["owner"],
                    ordinal=r["ordinal"],
                    embedding=emb,
                )
            )
        return [
            h.as_dict()
            for h in tmp.search(
                p.tenant, query, mode=mode, limit=limit, subject=p.subject
            )
        ]
