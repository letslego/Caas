# Redis backends

Redis can run as:

1. **Optional hot/index sidecar** — working memory + knowledge RediSearch when durable SoR is SQLite/Postgres (`CAAS_REDIS_URL`).
2. **Native context/memory SoR** — full multi-scope durable memory **and** profile / episodic / knowledge-meta / ops planes (`CAAS_DATABASE_URL=redis://…`).

```bash
pip install -e '.[redis]'
docker compose up -d redis   # redis/redis-stack-server (RediSearch + RedisJSON)
```

## Mode A — sidecar (`CAAS_REDIS_URL`)

Without a Redis database URL, CaaS keeps SQLite/Postgres as durable SoR and an in-process working store + `LocalSearchIndex`. Set `CAAS_REDIS_URL` (for example `redis://127.0.0.1:6379/0`) to use:

- `RedisWorkingBackend` for the hot plane
- `RedisSearchIndex` (Redis Stack) for knowledge BM25 / TAG / VECTOR — falls back to local if `FT.*` is missing

## Mode B — native SoR (`CAAS_DATABASE_URL=redis://…`)

```bash
export CAAS_DATABASE_URL=redis://127.0.0.1:6379/0
# CAAS_REDIS_URL optional; ContextService reuses the memory client for working + search
python examples/redis_memory_demo.py
```

`open_memory("redis://…")` returns `RedisMemory`. `ContextService` then uses `RedisLayers` for warm/control planes on the **same** Redis client. Durability depends on Redis AOF/replicas (reference target — configure in ops).

### Key layout (tenant hard wall)

Prefix `caas:m:{tenant}:`:

| Key | Type | Plane |
|---|---|---|
| `scope:{kind}:{scope_id}` | HASH | Durable scope meta (`owner`, `classification`) |
| `grants:{kind}:{scope_id}` | SET | Members `{subject}\|{permission}` |
| `mem:{id}` | HASH | Memory row (content, version, ACL fields) |
| `memidx:{kind}:{scope_id}` | ZSET | `created_at_ms → mem_id` |
| `rev:{id}:{version}` | HASH | Revision snapshot |
| `audit` | LIST | Append-only JSON audit lines |
| `profile:{subject}` | HASH | Fact key → JSON `{type,value,revision,updated_at}` |
| `profile:rev:{subject}` | STRING | Profile revision counter |
| `episode:{id}` / `episodes:{subject}` | HASH / ZSET | Episodic events |
| `kdoc:{id}` / `kchunk:{id}` / `kdoc:chunks:{doc_id}` / `kdocs` | HASH / ZSET / SET | Knowledge meta |
| `caps:{scope}:{scope_id}` / `kill` | HASH | Operational caps + kill switch |

Working keys remain `caas:working:{tenant}:{subject}:{session_id}` (HASH revision + payload). Knowledge search projection remains `caas:knowledge:{chunk_id}` when RediSearch is available.

### Durable memory ops

| Op | Behavior |
|---|---|
| `create_scope` / `grant` / `revoke` | HASH + SET; same ACL rules as SQLite/Postgres |
| `write` | HASH + ZSET index + revision `1` + audit |
| `get` / `search` | Tenant + clearance + grant filtered; lexical token score |
| `revise` | WATCH/MULTI CAS on `version`; tombstone removes ZSET member |
| `promote` | Copy write with `origin_id` + `promotion:` source |

## Working memory

`RedisWorkingBackend` implements `WorkingBackend`:

| Op | Behavior |
|---|---|
| `get` | HASH `payload`; drop if past `expires_at` |
| `cas` | WATCH/MULTI on `revision`; `HSET` + `EXPIRE` |
| `delete` | `DEL` |

## Knowledge searchable index

With Postgres/SQLite SoR, documents remain durable in SQL and chunks are **projected** into the search index. With Redis SoR, document/chunk **meta** lives in Redis layers; the same projection path feeds RediSearch or `LocalSearchIndex`.

### Schema (RediSearch)

Index `caas:knowledge` on HASH prefix `caas:knowledge:`:

| Field | Type | Role |
|---|---|---|
| `tenant`, `visibility`, `owner`, `source`, `document_id` | TAG | Keyword filters / ACL |
| `title` (weight 2.0), `content` (weight 1.0) | TEXT | **BM25** via `FT.SEARCH` / `SCORER BM25` |
| `ordinal` | NUMERIC | Chunk order |
| `embedding` | VECTOR HNSW FLOAT32 COSINE | **Semantic** KNN |

### Search modes (`POST /v1/knowledge/search`)

| Mode | Mechanism |
|---|---|
| `bm25` | Okapi BM25 over title+content (local) or RediSearch BM25 |
| `keyword` | Exact token coverage + phrase bonus (all query tokens required) |
| `semantic` | Cosine / HNSW over embeddings (`HashingEmbedder` by default) |
| `hybrid` | Reciprocal Rank Fusion (RRF, `k=60`) of the three ranked lists |

- **LocalSearchIndex** — default; unit tests and when RediSearch is absent.
- **RedisSearchIndex** — shared multi-instance projection; requires **Redis Stack**.

## Compose

`docker-compose.yml` includes `redis` (`redis/redis-stack-server:latest`) on port 6379 alongside Postgres.

## Not in Redis SoR (yet)

Temporal property graph, outbox → pgvector worker, and Postgres RLS stay on the PostgreSQL path. Redis-native mode is the governed context/memory substrate without graph projection.
