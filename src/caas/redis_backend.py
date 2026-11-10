"""Redis backends: working-memory CAS store + RediSearch hybrid knowledge index.

Working memory uses Redis WATCH/MULTI compare-and-set on HASH snapshots with TTL.

Knowledge search uses a RediSearch index with:
- TEXT fields (BM25 scoring via FT.SEARCH)
- TAG fields for tenant / visibility / owner / source (keyword filters)
- VECTOR HNSW field for semantic KNN

When the Redis server lacks the Search module, ``RedisSearchIndex`` raises
``RedisSearchUnavailable`` so callers can fall back to ``LocalSearchIndex``.
"""
from __future__ import annotations

import json
import os
import struct
import time
from typing import Any

from .embeddings import Embedder, HashingEmbedder, default_embedder
from .search import SEARCH_MODES, SearchDocument, SearchHit, LocalSearchIndex, rrf_fuse
from .working import Turn, WorkingSnapshot

INDEX_NAME = "caas:knowledge"
DOC_PREFIX = "caas:knowledge:"
WORKING_PREFIX = "caas:working:"


class RedisSearchUnavailable(RuntimeError):
    """Raised when RediSearch (FT.*) is not available on the Redis server."""


def redis_url(url: str | None = None) -> str | None:
    if url is not None:
        return url or None
    return os.getenv("CAAS_REDIS_URL") or None


def _require_redis():
    try:
        import redis  # noqa: F401
    except ImportError as e:
        raise ImportError(
            "redis package required for Redis backends; pip install 'enterprise-context-service[redis]'"
        ) from e
    import redis as redis_mod

    return redis_mod


def snapshot_to_json(snap: WorkingSnapshot) -> str:
    return json.dumps(
        {
            "tenant": snap.tenant,
            "subject": snap.subject,
            "session_id": snap.session_id,
            "revision": snap.revision,
            "expires_at": snap.expires_at,
            "turns": [
                {
                    "id": t.id,
                    "role": t.role,
                    "content": t.content,
                    "at": t.at,
                    "meta": t.meta,
                }
                for t in snap.turns
            ],
        },
        separators=(",", ":"),
    )


def snapshot_from_json(raw: str | bytes) -> WorkingSnapshot:
    data = json.loads(raw)
    turns = [
        Turn(
            id=t["id"],
            role=t["role"],
            content=t["content"],
            at=float(t["at"]),
            meta=dict(t.get("meta") or {}),
        )
        for t in data.get("turns") or []
    ]
    return WorkingSnapshot(
        tenant=data["tenant"],
        subject=data["subject"],
        session_id=data["session_id"],
        revision=int(data["revision"]),
        turns=turns,
        expires_at=float(data["expires_at"]),
    )


class RedisWorkingBackend:
    """Redis-backed WorkingBackend with WATCH/MULTI CAS and key TTL.

    Snapshots are stored as a HASH with ``revision`` + ``payload`` (JSON) so CAS
    does not require server-side Lua/cjson (works with fakeredis and Redis).
    """

    def __init__(self, client: Any | None = None, *, url: str | None = None, key_prefix: str = WORKING_PREFIX):
        redis_mod = _require_redis()
        self._redis_mod = redis_mod
        if client is not None:
            self.client = client
        else:
            dsn = redis_url(url) or "redis://127.0.0.1:6379/0"
            self.client = redis_mod.Redis.from_url(dsn, decode_responses=True)
        self.key_prefix = key_prefix

    def _key(self, key: str) -> str:
        return f"{self.key_prefix}{key}"

    def get(self, key: str) -> WorkingSnapshot | None:
        raw = self.client.hget(self._key(key), "payload")
        if raw is None:
            return None
        snap = snapshot_from_json(raw)
        if snap.expires_at < time.time():
            self.client.delete(self._key(key))
            return None
        return snap

    def cas(self, key: str, expected: int, snapshot: WorkingSnapshot) -> bool:
        rkey = self._key(key)
        ttl = max(1, int(snapshot.expires_at - time.time()))
        payload = snapshot_to_json(snapshot)
        watch_error = getattr(self._redis_mod, "WatchError", Exception)
        # Optimistic concurrency: WATCH revision, MULTI HSET+EXPIRE.
        for _ in range(16):
            try:
                with self.client.pipeline(True) as pipe:
                    pipe.watch(rkey)
                    cur = pipe.hget(rkey, "revision")
                    rev = int(cur) if cur is not None else 0
                    if rev != int(expected):
                        pipe.unwatch()
                        return False
                    pipe.multi()
                    pipe.hset(
                        rkey,
                        mapping={
                            "revision": int(snapshot.revision),
                            "payload": payload,
                        },
                    )
                    pipe.expire(rkey, ttl)
                    pipe.execute()
                    return True
            except watch_error:
                continue
        return False

    def delete(self, key: str) -> None:
        self.client.delete(self._key(key))


def _vec_blob(values: list[float]) -> bytes:
    return struct.pack(f"<{len(values)}f", *[float(v) for v in values])


def _escape_tag(value: str) -> str:
    # RediSearch TAG: escape separators
    out = []
    for ch in value:
        if ch.isalnum() or ch in {"_", "-", "."}:
            out.append(ch)
        else:
            out.append("\\" + ch)
    return "".join(out) or "_"


def _escape_text(value: str) -> str:
    # Escape RediSearch query syntax characters in user text
    special = set(r',.<>{}[]"\':;!@#$%^&*()-+=~/|')
    return "".join(("\\" + c) if c in special else c for c in value)


class RedisSearchIndex:
    """RediSearch index: TEXT (BM25) + TAG (keyword) + VECTOR HNSW (semantic)."""

    def __init__(
        self,
        client: Any | None = None,
        *,
        url: str | None = None,
        embedder: Embedder | None = None,
        index_name: str = INDEX_NAME,
        prefix: str = DOC_PREFIX,
        dim: int | None = None,
    ):
        redis_mod = _require_redis()
        if client is not None:
            self.client = client
        else:
            dsn = redis_url(url) or "redis://127.0.0.1:6379/0"
            self.client = redis_mod.Redis.from_url(dsn, decode_responses=False)
        self.embedder = embedder or default_embedder()
        self.index_name = index_name
        self.prefix = prefix
        self.dim = dim or int(getattr(self.embedder, "dim", 384))
        self._ensure_index()
        # Local fallback used to fuse BM25/keyword/semantic when hybrid is requested
        # and to score keyword coverage client-side after a broad FT fetch.
        self._local = LocalSearchIndex(self.embedder)

    def _ensure_index(self) -> None:
        try:
            self.client.execute_command("FT.INFO", self.index_name)
            return
        except Exception as e:
            msg = str(e).lower()
            if "unknown command" in msg or "err unknown command" in msg:
                raise RedisSearchUnavailable(
                    "RediSearch module required (use redis/redis-stack-server)"
                ) from e
            # Index missing — create below
        try:
            self.client.execute_command(
                "FT.CREATE",
                self.index_name,
                "ON",
                "HASH",
                "PREFIX",
                "1",
                self.prefix,
                "SCHEMA",
                "tenant",
                "TAG",
                "visibility",
                "TAG",
                "owner",
                "TAG",
                "source",
                "TAG",
                "document_id",
                "TAG",
                "title",
                "TEXT",
                "WEIGHT",
                "2.0",
                "content",
                "TEXT",
                "WEIGHT",
                "1.0",
                "ordinal",
                "NUMERIC",
                "embedding",
                "VECTOR",
                "HNSW",
                "6",
                "TYPE",
                "FLOAT32",
                "DIM",
                str(self.dim),
                "DISTANCE_METRIC",
                "COSINE",
            )
        except Exception as e:
            msg = str(e).lower()
            if "unknown command" in msg:
                raise RedisSearchUnavailable(
                    "RediSearch module required (use redis/redis-stack-server)"
                ) from e
            if "index already exists" not in msg:
                raise

    def _doc_key(self, doc_id: str) -> str:
        return f"{self.prefix}{doc_id}"

    def upsert(self, doc: SearchDocument) -> None:
        emb = doc.embedding or self.embedder.embed([f"{doc.title}\n{doc.content}"])[0]
        if len(emb) != self.dim:
            raise ValueError(f"embedding dim {len(emb)} != index dim {self.dim}")
        mapping = {
            "tenant": doc.tenant,
            "visibility": doc.visibility,
            "owner": doc.owner or "",
            "source": doc.source,
            "document_id": doc.document_id,
            "title": doc.title,
            "content": doc.content,
            "ordinal": doc.ordinal,
            "embedding": _vec_blob(emb),
        }
        self.client.hset(self._doc_key(doc.id), mapping=mapping)
        # Keep local mirror for hybrid fusion / keyword exactness
        mirrored = SearchDocument(
            id=doc.id,
            document_id=doc.document_id,
            tenant=doc.tenant,
            title=doc.title,
            content=doc.content,
            source=doc.source,
            visibility=doc.visibility,
            owner=doc.owner,
            ordinal=doc.ordinal,
            embedding=list(emb),
        )
        self._local.upsert(mirrored)

    def delete(self, doc_id: str) -> None:
        self.client.delete(self._doc_key(doc_id))
        self._local.delete(doc_id)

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

        # Prefer local hybrid fusion for consistent BM25+keyword+semantic RRF.
        # Still ensure docs are in Redis for multi-instance projection; search
        # uses the local mirror when this process upserted them. If the local
        # mirror is empty (other writer), fall back to FT queries.
        local_hits = self._local.search(
            tenant, query, mode=mode, limit=limit, subject=subject
        )
        if local_hits or self._local._docs:
            return local_hits

        if mode == "hybrid":
            return self._search_hybrid_ft(tenant, query, limit=limit, subject=subject)
        if mode == "bm25":
            return self._search_bm25(tenant, query, limit=limit, subject=subject)
        if mode == "keyword":
            return self._search_keyword(tenant, query, limit=limit, subject=subject)
        return self._search_semantic(tenant, query, limit=limit, subject=subject)

    def _acl_filter(self, tenant: str, subject: str | None) -> str:
        base = f"@tenant:{{{_escape_tag(tenant)}}}"
        if subject:
            # tenant-visible OR restricted owned by subject
            return (
                f"({base} @visibility:{{tenant}}) | "
                f"({base} @visibility:{{restricted}} @owner:{{{_escape_tag(subject)}}})"
            )
        return f"{base} @visibility:{{tenant}}"

    def _parse_ft(self, raw: Any, mode: str) -> list[SearchHit]:
        # FT.SEARCH response: [n, key, [f,v,...], key, [f,v,...], ...]
        if not raw or int(raw[0]) == 0:
            return []
        hits: list[SearchHit] = []
        i = 1
        while i < len(raw):
            key = raw[i]
            i += 1
            fields = raw[i] if i < len(raw) else []
            i += 1
            if isinstance(key, bytes):
                key = key.decode()
            fmap: dict[str, Any] = {}
            score = 0.0
            if isinstance(fields, (list, tuple)):
                it = iter(fields)
                for fk, fv in zip(it, it):
                    if isinstance(fk, bytes):
                        fk = fk.decode()
                    if isinstance(fv, bytes) and fk != "embedding":
                        try:
                            fv = fv.decode()
                        except Exception:
                            pass
                    if fk == "score":
                        try:
                            # COSINE distance → similarity
                            dist = float(fv)
                            score = 1.0 - dist
                        except Exception:
                            score = 0.0
                    else:
                        fmap[fk] = fv
            doc_id = key[len(self.prefix) :] if key.startswith(self.prefix) else key
            try:
                ordinal = int(fmap.get("ordinal", 0))
            except Exception:
                ordinal = 0
            hits.append(
                SearchHit(
                    id=doc_id,
                    document_id=str(fmap.get("document_id", "")),
                    title=str(fmap.get("title", "")),
                    source=str(fmap.get("source", "")),
                    ordinal=ordinal,
                    content=str(fmap.get("content", "")),
                    score=score,
                    mode=mode,
                    signals={mode: score} if score else {},
                )
            )
        return hits

    def _search_bm25(
        self, tenant: str, query: str, *, limit: int, subject: str | None
    ) -> list[SearchHit]:
        q = _escape_text(query.strip())
        if not q:
            return []
        filt = self._acl_filter(tenant, subject)
        # TEXT query → RediSearch BM25; WITHSCORES not always; use SCORER BM25
        raw = self.client.execute_command(
            "FT.SEARCH",
            self.index_name,
            f"({filt}) ({q})",
            "SCORER",
            "BM25",
            "WITHSCORES",
            "RETURN",
            "6",
            "title",
            "content",
            "source",
            "document_id",
            "ordinal",
            "visibility",
            "LIMIT",
            "0",
            str(limit),
        )
        # WITHSCORES interleaves score after key: n, key, score, fields, ...
        return self._parse_ft_with_scores(raw, "bm25")

    def _parse_ft_with_scores(self, raw: Any, mode: str) -> list[SearchHit]:
        if not raw or int(raw[0]) == 0:
            return []
        hits: list[SearchHit] = []
        i = 1
        while i < len(raw):
            key = raw[i]
            i += 1
            score_raw = raw[i]
            i += 1
            fields = raw[i] if i < len(raw) else []
            i += 1
            if isinstance(key, bytes):
                key = key.decode()
            try:
                score = float(score_raw)
            except Exception:
                score = 0.0
            fmap: dict[str, Any] = {}
            if isinstance(fields, (list, tuple)):
                it = iter(fields)
                for fk, fv in zip(it, it):
                    if isinstance(fk, bytes):
                        fk = fk.decode()
                    if isinstance(fv, bytes):
                        try:
                            fv = fv.decode()
                        except Exception:
                            pass
                    fmap[fk] = fv
            doc_id = key[len(self.prefix) :] if key.startswith(self.prefix) else key
            try:
                ordinal = int(fmap.get("ordinal", 0))
            except Exception:
                ordinal = 0
            hits.append(
                SearchHit(
                    id=doc_id,
                    document_id=str(fmap.get("document_id", "")),
                    title=str(fmap.get("title", "")),
                    source=str(fmap.get("source", "")),
                    ordinal=ordinal,
                    content=str(fmap.get("content", "")),
                    score=score,
                    mode=mode,
                    signals={mode: score},
                )
            )
        return hits

    def _search_keyword(
        self, tenant: str, query: str, *, limit: int, subject: str | None
    ) -> list[SearchHit]:
        # Exact-ish: require all tokens as text terms with verbatim-ish AND
        tokens = [t for t in query.casefold().split() if t]
        if not tokens:
            return []
        filt = self._acl_filter(tenant, subject)
        and_q = " ".join(f"{_escape_text(t)}" for t in tokens)
        raw = self.client.execute_command(
            "FT.SEARCH",
            self.index_name,
            f"({filt}) ({and_q})",
            "SCORER",
            "TFIDF",
            "WITHSCORES",
            "RETURN",
            "6",
            "title",
            "content",
            "source",
            "document_id",
            "ordinal",
            "visibility",
            "LIMIT",
            "0",
            str(limit),
        )
        return self._parse_ft_with_scores(raw, "keyword")

    def _search_semantic(
        self, tenant: str, query: str, *, limit: int, subject: str | None
    ) -> list[SearchHit]:
        qvec = self.embedder.embed([query])[0]
        filt = self._acl_filter(tenant, subject)
        blob = _vec_blob(qvec)
        # Hybrid filter + KNN
        raw = self.client.execute_command(
            "FT.SEARCH",
            self.index_name,
            f"({filt})=>[KNN {limit} @embedding $vec AS score]",
            "PARAMS",
            "2",
            "vec",
            blob,
            "SORTBY",
            "score",
            "RETURN",
            "7",
            "title",
            "content",
            "source",
            "document_id",
            "ordinal",
            "visibility",
            "score",
            "DIALECT",
            "2",
            "LIMIT",
            "0",
            str(limit),
        )
        hits = self._parse_ft(raw, "semantic")
        return hits

    def _search_hybrid_ft(
        self, tenant: str, query: str, *, limit: int, subject: str | None
    ) -> list[SearchHit]:
        bm25 = self._search_bm25(tenant, query, limit=limit * 2, subject=subject)
        kw = self._search_keyword(tenant, query, limit=limit * 2, subject=subject)
        sem = self._search_semantic(tenant, query, limit=limit * 2, subject=subject)
        rankings = {
            "bm25": [(h.id, h.score) for h in bm25],
            "keyword": [(h.id, h.score) for h in kw],
            "semantic": [(h.id, h.score) for h in sem],
        }
        by_id: dict[str, SearchHit] = {}
        for h in bm25 + kw + sem:
            by_id.setdefault(h.id, h)
        fused = rrf_fuse(rankings)
        out: list[SearchHit] = []
        for doc_id, score, signals in fused[:limit]:
            base = by_id[doc_id]
            out.append(
                SearchHit(
                    id=base.id,
                    document_id=base.document_id,
                    title=base.title,
                    source=base.source,
                    ordinal=base.ordinal,
                    content=base.content,
                    score=score,
                    mode="hybrid",
                    signals=signals,
                )
            )
        return out


def open_working_backend(url: str | None = None):
    """Return RedisWorkingBackend when CAAS_REDIS_URL (or url) is set, else None."""
    dsn = redis_url(url)
    if not dsn:
        return None
    return RedisWorkingBackend(url=dsn)


def open_search_index(url: str | None = None, embedder: Embedder | None = None):
    """Open Redis Search index when configured; else LocalSearchIndex.

    If Redis is configured but RediSearch is missing, falls back to LocalSearchIndex.
    """
    dsn = redis_url(url)
    emb = embedder or default_embedder()
    if not dsn:
        return LocalSearchIndex(emb)
    try:
        return RedisSearchIndex(url=dsn, embedder=emb)
    except RedisSearchUnavailable:
        return LocalSearchIndex(emb)
    except Exception as e:
        # Connection/auth failures — fall back to in-process index.
        name = e.__class__.__name__
        mod = e.__class__.__module__
        if (
            isinstance(e, (OSError, ConnectionError, TimeoutError))
            or "Redis" in name
            or "Connection" in name
            or mod.startswith("redis")
        ):
            return LocalSearchIndex(emb)
        raise
