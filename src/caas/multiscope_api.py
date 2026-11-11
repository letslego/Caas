"""Multi-scope API. Dev-only headers; production identity middleware required."""
from __future__ import annotations

import os
from datetime import datetime

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from .context_service import ContextService
from .factory import open_memory
from .multiscope import Conflict, Denied, Principal

app = FastAPI(title="CaaS multi-scope", version="0.8")
memory = open_memory(
    os.getenv("CAAS_DATABASE_URL")
    or os.getenv("DATABASE_URL")
    or os.getenv("CAAS_SCOPED_DB", "scoped.db")
)
context = ContextService(memory, redis_url=os.getenv("CAAS_REDIS_URL"))


class Scope(BaseModel):
    kind: str
    scope_id: str
    classification: str = "internal"


class Grant(BaseModel):
    kind: str
    scope_id: str
    subject: str
    permission: str


class Write(BaseModel):
    kind: str
    scope_id: str
    content: str
    source: str
    memory_type: str = "fact"
    classification: str = "internal"
    purpose: str = "assistant"


class Search(BaseModel):
    query: str
    scopes: list[tuple[str, str]]
    purpose: str = "assistant"
    limit: int = 20
    max_chars: int = 6000
    mode: str = Field(default="hybrid", pattern="^(hybrid|lexical|vector)$")


class Update(BaseModel):
    content: str = ""
    expected_version: int
    delete: bool = False


class Promote(BaseModel):
    target_kind: str
    target_id: str
    purpose: str = "assistant"


class UpsertNode(BaseModel):
    label: str
    kind: str = "entity"
    attrs: dict = Field(default_factory=dict)
    memory_id: str | None = None


class Relate(BaseModel):
    src_label: str
    relation: str
    dst_label: str
    src_kind: str = "entity"
    dst_kind: str = "entity"
    attrs: dict = Field(default_factory=dict)
    memory_id: str | None = None
    replace: bool = True


class Unrelate(BaseModel):
    edge_id: str | None = None
    src_label: str | None = None
    relation: str | None = None
    dst_label: str | None = None
    src_kind: str = "entity"
    dst_kind: str = "entity"


class Neighbors(BaseModel):
    label: str
    relation: str | None = None
    direction: str = Field(default="both", pattern="^(out|in|both)$")
    kind: str = "entity"
    at: datetime | None = None
    limit: int = 50


class PathQuery(BaseModel):
    src_label: str
    dst_label: str
    max_hops: int = 3
    relation: str | None = None
    src_kind: str = "entity"
    dst_kind: str = "entity"
    at: datetime | None = None


class SubgraphQuery(BaseModel):
    label: str
    hops: int = 1
    kind: str = "entity"
    at: datetime | None = None
    limit: int = 100


class HistoryQuery(BaseModel):
    node_id: str | None = None
    edge_id: str | None = None
    label: str | None = None
    kind: str = "entity"


def principal(
    x_verified_tenant: str | None = Header(None),
    x_verified_subject: str | None = Header(None),
    x_verified_groups: str = Header(""),
):
    if os.getenv("CAAS_UNSAFE_DEV_HEADERS") != "1":
        raise HTTPException(503, "Verified identity middleware required")
    if not x_verified_tenant or not x_verified_subject:
        raise HTTPException(401, "Missing identity")
    return Principal(
        x_verified_tenant,
        x_verified_subject,
        frozenset(filter(None, x_verified_groups.split(","))),
    )


def run(fn):
    try:
        return fn()
    except Denied:
        raise HTTPException(403, "Forbidden")
    except KeyError:
        raise HTTPException(404, "Not found")
    except Conflict as e:
        raise HTTPException(409, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))


def require_graph():
    if not hasattr(memory, "relate"):
        raise HTTPException(501, "Graph requires PostgreSQL backend")


class Turn(BaseModel):
    session_id: str
    role: str
    content: str


class ProfileFact(BaseModel):
    key: str
    value: str
    type: str = "string"


class EpisodeIn(BaseModel):
    kind: str
    title: str
    detail: str = ""
    attrs: dict = Field(default_factory=dict)


class KnowledgeIn(BaseModel):
    title: str
    content: str
    source: str
    visibility: str = "tenant"


class AssembleIn(BaseModel):
    session_id: str
    query: str
    scopes: list[tuple[str, str]]
    max_chars: int = 8000
    purpose: str = "assistant"
    mode: str = Field(default="hybrid", pattern="^(hybrid|lexical|vector)$")
    include_operational: bool = False
    include_metrics: bool = True
    include_ontology: bool = True


class MetricIn(BaseModel):
    key: str
    name: str
    description: str
    formula: str
    unit: str | None = None
    grain: str | None = None
    dimensions: list[str] | None = None
    classification: str = "internal"
    purpose: str = "assistant"
    source: str = "catalog"


class MetricRevise(BaseModel):
    expected_version: int
    name: str | None = None
    description: str | None = None
    formula: str | None = None
    unit: str | None = None
    grain: str | None = None
    dimensions: list[str] | None = None
    classification: str | None = None
    purpose: str | None = None
    source: str | None = None
    deprecate: bool = False


class MetricSearch(BaseModel):
    query: str
    limit: int = 10
    purpose: str = "assistant"


class ConceptIn(BaseModel):
    key: str
    preferred_label: str
    definition: str
    concept_type: str = "entity"
    classification: str = "internal"
    purpose: str = "assistant"
    source: str = "ontology"
    synonyms: list[str] | None = None


class TermIn(BaseModel):
    concept_id: str
    term: str
    is_preferred: bool = False
    lang: str = "en"
    purpose: str = "assistant"


class RelateIn(BaseModel):
    src_key: str
    relation: str
    dst_key: str
    attrs: dict = Field(default_factory=dict)
    purpose: str = "assistant"


class OntologySearch(BaseModel):
    query: str
    limit: int = 10
    purpose: str = "assistant"


class CapsIn(BaseModel):
    scope: str = "tenant"
    scope_id: str | None = None
    max_steps: int | None = None
    max_spend_micros: int | None = None


class KillIn(BaseModel):
    engaged: bool
    reason: str = ""


@app.get("/healthz")
def health():
    return {
        "status": "ok",
        "backend": type(memory).__name__,
        "version": "0.8",
        "planes": [
            "working",
            "profile",
            "durable",
            "metrics",
            "ontology",
            "episodic",
            "knowledge",
            "graph",
            "operational",
        ],
    }


@app.post("/v1/scopes")
def scope(req: Scope, p: Principal = Depends(principal)):
    return run(lambda: memory.create_scope(p, req.kind, req.scope_id, req.classification)) or {
        "ok": True
    }


@app.post("/v1/grants")
def grant(req: Grant, p: Principal = Depends(principal)):
    return run(
        lambda: memory.grant(p, req.kind, req.scope_id, req.subject, req.permission)
    ) or {"ok": True}


@app.delete("/v1/grants")
def revoke(req: Grant, p: Principal = Depends(principal)):
    return run(
        lambda: memory.revoke(p, req.kind, req.scope_id, req.subject, req.permission)
    ) or {"ok": True}


@app.post("/v1/memories")
def write(req: Write, p: Principal = Depends(principal)):
    payload = req.model_dump()
    payload["sid"] = payload.pop("scope_id")
    return run(lambda: memory.write(p, **payload))


@app.get("/v1/memories/{mid}")
def get(mid: str, p: Principal = Depends(principal)):
    return run(lambda: memory.get(p, mid))


@app.patch("/v1/memories/{mid}")
def update(mid: str, req: Update, p: Principal = Depends(principal)):
    return run(lambda: memory.revise(p, mid, **req.model_dump())) or {"deleted": True}


@app.post("/v1/memories/{mid}/promote")
def promote(mid: str, req: Promote, p: Principal = Depends(principal)):
    return run(lambda: memory.promote(p, mid, **req.model_dump()))


@app.post("/v1/context:retrieve")
def search(req: Search, p: Principal = Depends(principal)):
    kwargs = req.model_dump()
    if not hasattr(memory, "embedder"):
        kwargs.pop("mode", None)
    return run(lambda: memory.search(p, **kwargs))


@app.post("/v1/graph/nodes")
def upsert_node(req: UpsertNode, p: Principal = Depends(principal)):
    require_graph()
    return run(lambda: memory.upsert_node(p, **req.model_dump()))


@app.get("/v1/graph/nodes/{node_id}")
def get_node(
    node_id: str,
    at: datetime | None = Query(None),
    p: Principal = Depends(principal),
):
    require_graph()
    return run(lambda: memory.get_node(p, node_id=node_id, at=at))


@app.delete("/v1/graph/nodes/{node_id}")
def close_node(node_id: str, p: Principal = Depends(principal)):
    require_graph()
    return run(lambda: memory.close_node(p, node_id))


@app.post("/v1/graph/relate")
def relate(req: Relate, p: Principal = Depends(principal)):
    require_graph()
    return run(lambda: memory.relate(p, **req.model_dump()))


@app.post("/v1/graph/unrelate")
def unrelate(req: Unrelate, p: Principal = Depends(principal)):
    require_graph()
    return run(lambda: memory.unrelate(p, **req.model_dump()))


@app.post("/v1/graph/neighbors")
def neighbors(req: Neighbors, p: Principal = Depends(principal)):
    require_graph()
    return run(lambda: memory.neighbors(p, **req.model_dump()))


@app.post("/v1/graph/path")
def path(req: PathQuery, p: Principal = Depends(principal)):
    require_graph()
    return run(lambda: memory.path(p, **req.model_dump()))


@app.post("/v1/graph/subgraph")
def subgraph(req: SubgraphQuery, p: Principal = Depends(principal)):
    require_graph()
    return run(lambda: memory.subgraph(p, **req.model_dump()))


@app.post("/v1/graph/history")
def history(req: HistoryQuery, p: Principal = Depends(principal)):
    require_graph()
    return run(lambda: memory.history(p, **req.model_dump()))


@app.post("/v1/admin/outbox:drain")
def drain(p: Principal = Depends(principal)):
    if type(memory).__name__ != "PostgresMemory":
        raise HTTPException(501, "Outbox requires PostgreSQL backend")
    from .worker import process_batch

    return {"processed": process_batch(memory)}


@app.post("/v1/sessions/{session_id}/turns")
def append_turn(session_id: str, req: Turn, p: Principal = Depends(principal)):
    snap = run(
        lambda: context.append_turn(p, session_id or req.session_id, req.role, req.content)
    )
    return {
        "revision": snap.revision,
        "turns": [{"id": t.id, "role": t.role, "content": t.content} for t in snap.turns],
    }


@app.get("/v1/sessions/{session_id}/memory")
def get_working(session_id: str, p: Principal = Depends(principal)):
    snap = context.get_working(p, session_id)
    return {
        "revision": snap.revision,
        "turns": [{"id": t.id, "role": t.role, "content": t.content} for t in snap.turns],
    }


@app.delete("/v1/sessions/{session_id}")
def clear_session(session_id: str, p: Principal = Depends(principal)):
    return run(lambda: context.clear_working(p, session_id)) or {"ok": True}


@app.put("/v1/users/{user_id}/facts/{key}")
def put_fact(user_id: str, key: str, req: ProfileFact, p: Principal = Depends(principal)):
    if user_id != p.subject:
        raise HTTPException(403, "Forbidden")
    return run(lambda: context.set_profile_fact(p, key, req.value, type_=req.type))


@app.get("/v1/users/{user_id}/profile")
def get_profile(user_id: str, p: Principal = Depends(principal)):
    return run(lambda: context.get_profile(p, user_id))


@app.delete("/v1/users/{user_id}/facts/{key}")
def forget_fact(user_id: str, key: str, p: Principal = Depends(principal)):
    if user_id != p.subject:
        raise HTTPException(403, "Forbidden")
    return run(lambda: context.forget_profile_fact(p, key))


@app.post("/v1/episodes")
def post_episode(req: EpisodeIn, p: Principal = Depends(principal)):
    return run(lambda: context.record_episode(p, req.kind, req.title, req.detail, attrs=req.attrs))


@app.get("/v1/episodes")
def get_episodes(limit: int = 20, p: Principal = Depends(principal)):
    return run(lambda: context.list_episodes(p, limit=limit))


@app.post("/v1/knowledge/documents")
def post_knowledge(req: KnowledgeIn, p: Principal = Depends(principal)):
    return run(
        lambda: context.ingest_document(
            p, req.title, req.content, req.source, visibility=req.visibility
        )
    )


class KnowledgeSearch(BaseModel):
    query: str
    limit: int = 8
    mode: str = Field(default="hybrid", pattern="^(hybrid|bm25|keyword|semantic)$")


@app.post("/v1/knowledge/search")
def knowledge_search(req: KnowledgeSearch, p: Principal = Depends(principal)):
    return run(
        lambda: context.search_knowledge(
            p, req.query, limit=req.limit, mode=req.mode
        )
    )


@app.post("/v1/metrics")
def post_metric(req: MetricIn, p: Principal = Depends(principal)):
    return run(lambda: context.upsert_metric(p, **req.model_dump()))


@app.get("/v1/metrics/{metric_id}")
def get_metric(metric_id: str, purpose: str = "assistant", p: Principal = Depends(principal)):
    return run(lambda: context.get_metric(p, metric_id, purpose=purpose))


@app.patch("/v1/metrics/{metric_id}")
def patch_metric(metric_id: str, req: MetricRevise, p: Principal = Depends(principal)):
    data = req.model_dump()
    expected = data.pop("expected_version")
    return run(lambda: context.revise_metric(p, metric_id, expected, **data))


@app.post("/v1/metrics:search")
def metrics_search(req: MetricSearch, p: Principal = Depends(principal)):
    return run(
        lambda: context.search_metrics(
            p, req.query, limit=req.limit, purpose=req.purpose
        )
    )


@app.post("/v1/ontology/concepts")
def post_concept(req: ConceptIn, p: Principal = Depends(principal)):
    return run(lambda: context.upsert_concept(p, **req.model_dump()))


@app.get("/v1/ontology/concepts/{concept_id}")
def get_concept_api(
    concept_id: str, purpose: str = "assistant", p: Principal = Depends(principal)
):
    return run(lambda: context.get_concept(p, concept_id, purpose=purpose))


@app.post("/v1/ontology/terms")
def post_term(req: TermIn, p: Principal = Depends(principal)):
    return run(lambda: context.add_term(p, **req.model_dump()))


@app.post("/v1/ontology/relate")
def post_relate(req: RelateIn, p: Principal = Depends(principal)):
    return run(lambda: context.relate_concepts(p, **req.model_dump()))


@app.post("/v1/ontology:search")
def ontology_search(req: OntologySearch, p: Principal = Depends(principal)):
    return run(
        lambda: context.search_ontology(
            p, req.query, limit=req.limit, purpose=req.purpose
        )
    )


@app.post("/v1/context:assemble")
def assemble(req: AssembleIn, p: Principal = Depends(principal)):
    return run(lambda: context.assemble(p, **req.model_dump()))


@app.get("/v1/caps")
def caps_get(p: Principal = Depends(principal)):
    c = context.get_caps(p)
    return c.__dict__


@app.put("/v1/caps")
def caps_put(req: CapsIn, p: Principal = Depends(principal)):
    c = run(lambda: context.set_caps(p, **req.model_dump()))
    return c.__dict__


@app.put("/v1/kill-switch")
def kill_put(req: KillIn, p: Principal = Depends(principal)):
    return run(lambda: context.set_kill_switch(p, req.engaged, req.reason))


@app.get("/v1/kill-switch")
def kill_get(p: Principal = Depends(principal)):
    return context.kill_switch_status(p)
