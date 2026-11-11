"""Unified context service: Memlayer planes + CaaS durable scopes under NFRs."""
from __future__ import annotations

import json
from typing import Any

from .assemble import assemble_pack
from .embeddings import default_embedder
from .episodes import EpisodesMixin
from .knowledge import KnowledgeMixin
from .layers_sql import POSTGRES_LAYERS, SQLITE_LAYERS
from .metrics import MetricsMixin
from .multiscope import Denied, Principal
from .ontology import OntologyMixin
from .ops import OpsMixin
from .profile import ProfileMixin
from .redis_backend import open_search_index, open_working_backend
from .search import SearchIndex
from .working import WorkingMemory


class _SqliteLayers:
    def __init__(self, db):
        self.db = db
        self.db.executescript(SQLITE_LAYERS)

    def execute(self, sql: str, params: tuple = ()):
        # SQLite uses ?
        self.db.execute(sql, params)

    def fetchone(self, sql: str, params: tuple = ()):
        return self.db.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: tuple = ()):
        return self.db.execute(sql, params).fetchall()

    def commit(self):
        # Memory uses isolation_level=None (autocommit) typically
        try:
            self.db.commit()
        except Exception:
            pass


class _PostgresLayers:
    def __init__(self, conn, tenant_setter=True):
        self.conn = conn
        with self.conn.cursor() as cur:
            cur.execute(POSTGRES_LAYERS)
        self.conn.commit()
        self._tenant = None

    def set_tenant(self, tenant: str):
        self._tenant = tenant

    def execute(self, sql: str, params: tuple = ()):
        pg = sql.replace("?", "%s")
        # SQLite UPSERT uses ON CONFLICT(tenant, subject) — valid in PG too for our DDL
        with self.conn.cursor() as cur:
            if self._tenant:
                cur.execute("SELECT set_config('caas.tenant', %s, true)", (self._tenant,))
            cur.execute(pg, params)

    def fetchone(self, sql: str, params: tuple = ()):
        pg = sql.replace("?", "%s")
        with self.conn.cursor() as cur:
            if self._tenant:
                cur.execute("SELECT set_config('caas.tenant', %s, true)", (self._tenant,))
            cur.execute(pg, params)
            return cur.fetchone()

    def fetchall(self, sql: str, params: tuple = ()):
        pg = sql.replace("?", "%s")
        with self.conn.cursor() as cur:
            if self._tenant:
                cur.execute("SELECT set_config('caas.tenant', %s, true)", (self._tenant,))
            cur.execute(pg, params)
            return list(cur.fetchall())

    def commit(self):
        self.conn.commit()


class ContextService(
    OpsMixin, ProfileMixin, EpisodesMixin, KnowledgeMixin, MetricsMixin, OntologyMixin
):
    """Facade over durable Memory/PostgresMemory + hot/warm planes."""

    def __init__(
        self,
        memory,
        working: WorkingMemory | None = None,
        *,
        search_index: SearchIndex | None = None,
        embedder=None,
        redis_url: str | None = None,
    ):
        self.memory = memory
        self.embedder = embedder or getattr(memory, "embedder", None) or default_embedder()
        if working is not None:
            self.working = working
        else:
            backend = open_working_backend(redis_url)
            self.working = WorkingMemory(backend=backend) if backend else WorkingMemory()
        self.search_index: SearchIndex = search_index or open_search_index(
            redis_url, embedder=self.embedder
        )
        if type(memory).__name__ == "PostgresMemory":
            self._layers = _PostgresLayers(memory.conn)
        else:
            self._layers = _SqliteLayers(memory.db)

    # --- SQL bridge for mixins ---
    def _layer_execute(self, sql: str, params: tuple = ()) -> None:
        self._layers.execute(sql, params)

    def _layer_fetchone(self, sql: str, params: tuple = ()):
        return self._layers.fetchone(sql, params)

    def _layer_fetchall(self, sql: str, params: tuple = ()):
        return self._layers.fetchall(sql, params)

    def _layer_commit(self) -> None:
        self._layers.commit()

    def _bind_tenant(self, p: Principal) -> None:
        if hasattr(self._layers, "set_tenant"):
            self._layers.set_tenant(p.tenant)

    # --- Working ---
    def append_turn(
        self, p: Principal, session_id: str, role: str, content: str, **meta: Any
    ):
        self._bind_tenant(p)
        self.assert_writes_allowed(p)
        self.record_usage(p, steps=1)
        return self.working.append(p.tenant, p.subject, session_id, role, content, meta=meta)

    def get_working(self, p: Principal, session_id: str):
        self._bind_tenant(p)
        return self.working.get(p.tenant, p.subject, session_id)

    def clear_working(self, p: Principal, session_id: str) -> None:
        self._bind_tenant(p)
        self.assert_writes_allowed(p)
        self.working.clear(p.tenant, p.subject, session_id)

    # Wrap mixin entrypoints to bind tenant for Postgres RLS
    def set_profile_fact(self, p: Principal, key: str, value: str, *, type_: str = "string"):
        self._bind_tenant(p)
        return ProfileMixin.set_profile_fact(self, p, key, value, type_=type_)

    def get_profile(self, p: Principal, subject: str | None = None):
        self._bind_tenant(p)
        return ProfileMixin.get_profile(self, p, subject)

    def forget_profile_fact(self, p: Principal, key: str):
        self._bind_tenant(p)
        return ProfileMixin.forget_profile_fact(self, p, key)

    def record_episode(self, p: Principal, kind: str, title: str, detail: str = "", **kw):
        self._bind_tenant(p)
        return EpisodesMixin.record_episode(self, p, kind, title, detail, **kw)

    def list_episodes(self, p: Principal, **kw):
        self._bind_tenant(p)
        return EpisodesMixin.list_episodes(self, p, **kw)

    def ingest_document(self, p: Principal, title: str, content: str, source: str, **kw):
        self._bind_tenant(p)
        return KnowledgeMixin.ingest_document(self, p, title, content, source, **kw)

    def search_knowledge(self, p: Principal, query: str, **kw):
        self._bind_tenant(p)
        return KnowledgeMixin.search_knowledge(self, p, query, **kw)

    def upsert_metric(self, p: Principal, *args, **kw):
        self._bind_tenant(p)
        return MetricsMixin.upsert_metric(self, p, *args, **kw)

    def get_metric(self, p: Principal, *args, **kw):
        self._bind_tenant(p)
        return MetricsMixin.get_metric(self, p, *args, **kw)

    def revise_metric(self, p: Principal, *args, **kw):
        self._bind_tenant(p)
        return MetricsMixin.revise_metric(self, p, *args, **kw)

    def search_metrics(self, p: Principal, *args, **kw):
        self._bind_tenant(p)
        return MetricsMixin.search_metrics(self, p, *args, **kw)

    def resolve_metrics(self, p: Principal, *args, **kw):
        self._bind_tenant(p)
        return MetricsMixin.resolve_metrics(self, p, *args, **kw)

    def upsert_concept(self, p: Principal, *args, **kw):
        self._bind_tenant(p)
        return OntologyMixin.upsert_concept(self, p, *args, **kw)

    def add_term(self, p: Principal, *args, **kw):
        self._bind_tenant(p)
        return OntologyMixin.add_term(self, p, *args, **kw)

    def relate_concepts(self, p: Principal, *args, **kw):
        self._bind_tenant(p)
        return OntologyMixin.relate_concepts(self, p, *args, **kw)

    def get_concept(self, p: Principal, *args, **kw):
        self._bind_tenant(p)
        return OntologyMixin.get_concept(self, p, *args, **kw)

    def search_ontology(self, p: Principal, *args, **kw):
        self._bind_tenant(p)
        return OntologyMixin.search_ontology(self, p, *args, **kw)

    def expand_query_terms(self, p: Principal, *args, **kw):
        self._bind_tenant(p)
        return OntologyMixin.expand_query_terms(self, p, *args, **kw)

    def reindex_knowledge(self, p: Principal) -> dict[str, int]:
        """Rebuild the searchable index for a tenant from durable SQL chunks."""
        self._bind_tenant(p)
        from .search import SearchDocument

        rows = self._layer_fetchall(
            """SELECT c.id, c.content, c.ordinal, d.id AS document_id, d.title, d.source, d.visibility, d.owner
               FROM knowledge_chunks c
               JOIN knowledge_documents d ON d.id = c.document_id
               WHERE c.tenant=?""",
            (p.tenant,),
        )
        # Clear local docs for tenant when possible
        docs = getattr(self.search_index, "_docs", None)
        if isinstance(docs, dict):
            for did, d in list(docs.items()):
                if d.tenant == p.tenant:
                    self.search_index.delete(did)
        n = 0
        for r in rows:
            emb = self.embedder.embed([f"{r['title']}\n{r['content']}"])[0]
            self.search_index.upsert(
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
            n += 1
        return {"indexed": n}

    def set_kill_switch(self, p: Principal, engaged: bool, reason: str = ""):
        self._bind_tenant(p)
        return OpsMixin.set_kill_switch(self, p, engaged, reason)

    def kill_switch_status(self, p: Principal):
        self._bind_tenant(p)
        return OpsMixin.kill_switch_status(self, p)

    def set_caps(
        self,
        p: Principal,
        scope: str = "tenant",
        scope_id: str | None = None,
        max_steps: int | None = None,
        max_spend_micros: int | None = None,
        **kw,
    ):
        self._bind_tenant(p)
        return OpsMixin.set_caps(
            self,
            p,
            scope=scope,
            scope_id=scope_id,
            max_steps=max_steps,
            max_spend_micros=max_spend_micros,
            **kw,
        )

    def get_caps(
        self, p: Principal, scope: str = "tenant", scope_id: str | None = None, **kw
    ):
        self._bind_tenant(p)
        return OpsMixin.get_caps(self, p, scope=scope, scope_id=scope_id, **kw)

    def record_usage(self, p: Principal, **kw):
        self._bind_tenant(p)
        return OpsMixin.record_usage(self, p, **kw)

    def assemble(
        self,
        p: Principal,
        session_id: str,
        query: str,
        scopes: list[tuple[str, str]],
        *,
        max_chars: int = 8000,
        purpose: str = "assistant",
        mode: str = "hybrid",
        include_operational: bool = False,
        include_metrics: bool = True,
        include_ontology: bool = True,
    ) -> dict[str, Any]:
        self._bind_tenant(p)
        profile = self.get_profile(p)
        kwargs = {"purpose": purpose, "limit": 20, "max_chars": max(500, max_chars // 2)}
        if hasattr(self.memory, "embedder"):
            kwargs["mode"] = mode
        try:
            durable = self.memory.search(p, query, scopes, **kwargs)
        except Denied:
            durable = {"context": "", "items": [], "manifest": []}
        episodes = self.list_episodes(p, limit=10)
        knowledge = self.search_knowledge(p, query, limit=8) if query.strip() else []
        metrics: list[dict[str, Any]] = []
        ontology: list[dict[str, Any]] = []
        if query.strip() and include_metrics:
            try:
                metrics = self.resolve_metrics(p, query, limit=5, purpose=purpose)
            except Denied:
                metrics = []
        if query.strip() and include_ontology:
            try:
                ontology = self.search_ontology(p, query, limit=5, purpose=purpose)
            except Denied:
                ontology = []
        operational = None
        if include_operational:
            operational = {
                "kill": self.kill_switch_status(p),
                "caps": self.get_caps(p).__dict__,
            }
        return assemble_pack(
            p=p,
            session_id=session_id,
            query=query,
            scopes=scopes,
            working=self.working,
            profile=profile,
            durable=durable,
            episodes=episodes,
            knowledge=knowledge,
            metrics=metrics,
            ontology=ontology,
            max_chars=max_chars,
            include_operational=include_operational,
            operational=operational,
        )


def open_context(url: str | None = None, **kwargs) -> ContextService:
    from .factory import open_memory

    redis = kwargs.pop("redis_url", None)
    search_index = kwargs.pop("search_index", None)
    working = kwargs.pop("working", None)
    embedder = kwargs.pop("embedder", None)
    return ContextService(
        open_memory(url, **kwargs),
        working=working,
        search_index=search_index,
        embedder=embedder,
        redis_url=redis,
    )
