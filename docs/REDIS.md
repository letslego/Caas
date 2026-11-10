# Redis backends

Optional Redis integration for the **working** (hot) plane and a **knowledge search index** with BM25, keyword, and semantic retrieval.

Set `CAAS_REDIS_URL` (for example `redis://127.0.0.1:6379/0`). Install the extra:

```bash
pip install -e '.[redis]'
docker compose up -d redis   # redis/redis-stack-server (RediSearch + RedisJSON)
```

Without Redis, CaaS keeps the in-process working store and an in-process `LocalSearchIndex` (same scoring model).

## Working memory

`RedisWorkingBackend` implements `WorkingBackend`:

| Op | Behavior |
|---|---|
| `get` | `GET` JSON snapshot; drop if past `expires_at` |
| `cas` | Lua script: decode revision, compare to expected, `SET` + `EX` TTL |
| `delete` | `DEL` |

Keys: `caas:working:{tenant}:{subject}:{session_id}`.

`ContextService` / the API pick Redis automatically when `CAAS_REDIS_URL` is set.

## Knowledge searchable index

Documents remain durable in SQLite/Postgres. On ingest, chunks are **projected** into a search index.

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

Response hits include `score`, `mode`, and optional per-channel `signals`.

### Local vs Redis

- **LocalSearchIndex** — default; used in unit tests and when Redis/RediSearch is absent. Implements BM25 + keyword + semantic + RRF in-process.
- **RedisSearchIndex** — shared multi-instance projection; requires **Redis Stack** (RediSearch). Falls back to local if `FT.*` is unavailable.

Rebuild a tenant projection after restart with `ContextService.reindex_knowledge(principal)`.

## Compose

`docker-compose.yml` includes `redis` (`redis/redis-stack-server:latest`) on port 6379 alongside Postgres.
