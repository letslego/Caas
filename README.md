# Enterprise Context-as-a-Service (CaaS)

Reference implementation of a governed enterprise context layer for agentic systems, with Google ADK-compatible session compaction.

## Documentation

| Doc | Description |
|---|---|
| [docs/INDEX.md](docs/INDEX.md) | Documentation map |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Layers, planes, read/write paths, trust boundaries |
| [docs/NFR.md](docs/NFR.md) | Latency, durability, isolation, security targets |
| [docs/API.md](docs/API.md) | Full REST API reference |
| [docs/SDK.md](docs/SDK.md) | Python SDK + MCP server |
| [docs/MULTI_SCOPE.md](docs/MULTI_SCOPE.md) | Scopes, ACLs, lifecycle |
| [docs/POSTGRES.md](docs/POSTGRES.md) | Postgres, pgvector, RLS, outbox |
| [docs/GRAPH.md](docs/GRAPH.md) | Temporal property graph |
| [docs/COMPACTION.md](docs/COMPACTION.md) | ADK compaction vs durable memory |
| [examples/README.md](examples/README.md) | Personal / team / org assistant samples |

## Architecture

Agent (Google ADK / other) → REST / SDK / MCP → identity/policy → context compiler → scoped memory + federated retrieval (Glean, Databricks, Starburst) → provenance-bearing context manifest.

ADK owns **session-event compaction** and persona UX. CaaS owns **durable scoped memory**, hot/warm planes, retrieval, and budgeted `assemble()`. Never compact authoritative source records. See [docs/COMPACTION.md](docs/COMPACTION.md).

### Overall flow (numbered)

```mermaid
flowchart TB
  U["1. User / host app"] --> ADK["2. Google ADK agent<br/>session · tools · model loop"]

  ADK -->|"3. before_model_callback"| ASM["4. CaaS assemble()"]
  ASM --> POL["5. Identity + policy<br/>tenant · grants · clearance · caps"]
  POL --> W["6. Working — hot turns"]
  POL --> P["7. Profile — subject facts"]
  POL --> D["8. Durable scopes"]
  POL --> E["9. Episodic events"]
  POL --> K["10. Knowledge docs"]

  D -->|"11. durable search<br/>query + scopes"| DS["scoped memory hits"]
  K -->|"12. knowledge search<br/>only if query ≠ empty"| IDX["13. Index: BM25 / keyword / semantic / hybrid"]
  IDX --> KH["knowledge hits"]

  W --> PACK["14. Budgeted pack<br/>working → profile → durable → episodic → knowledge"]
  P --> PACK
  DS --> PACK
  E --> PACK
  KH --> PACK
  PACK -->|"15. prompt + manifest"| ADK
  ADK -->|"16. model + tools"| OUT["17. Assistant response"]

  ADK -->|"18. after_model / after_tool"| WR["19. CaaS writes"]
  WR --> W
  WR --> P
  WR --> D
  WR --> E
  WR --> K
  K -->|"20. ingest projects chunks"| IDX
  D -->|"21. outbox worker Postgres"| VG["22. pgvector + temporal graph"]

  ADK -->|"23. ADK EventsCompaction ADK-owned"| CMP["24. optional durable write<br/>source=adk-compaction:…"]
  CMP --> D
```

### ADK callbacks → memory planes

Host wires ADK callbacks to CaaS (SDK / REST / MCP). Persona stays in ADK; CaaS is the context substrate.

| ADK hook (host) | Typical CaaS call | Planes touched | Notes |
|---|---|---|---|
| **before_model_callback** | `assemble(session, query, scopes)` | Working **R**, Profile **R**, Durable **R+search**, Episodic **R**, Knowledge **R+search** | Primary context inject; see search triggers below |
| **after_model_callback** | `append_turn(session, assistant, …)` | Working **W** | Keep hot transcript aligned with the model reply |
| **before_tool_callback** | optional `assemble` / `retrieve` refresh | Durable / Knowledge **R** | Use when a tool needs fresh scoped facts |
| **after_tool_callback** | `append_turn(…, tool, …)` and/or `write_memory` / `record_episode` | Working **W**; Durable / Episodic **W** | Tool I/O in working; promote durable facts explicitly |
| **after_agent_callback** | `append_turn` / optional `write_memory` | Working **W**; Durable **W** | End-of-turn persistence |
| **ADK session compaction** | ADK-internal; optional `write_memory(source=adk-compaction:…)` | Durable **W** only if host chooses | Compaction is **not** a CaaS plane; never replace source records |
| User message ingress (host) | `append_turn(session, user, …)` | Working **W** | Usually before `before_model` |
| Explicit agent tools / MCP | `write_memory`, `set_profile_fact`, `ingest_document`, `search_knowledge`, … | Per tool | Model-invoked; bind tenant/subject in the host, not from tool args alone |

**R** = read · **W** = write. Operational plane (kill switch / caps) gates **writes** on every mutating call; optional in assemble via `include_operational`.

### When search runs

Search is **not** continuous. It runs only on explicit retrieve/assemble/search paths:

| Trigger | Durable scoped search (`memory.search`) | Knowledge search (`search_knowledge`) |
|---|---|---|
| `POST /v1/context:assemble` / `caas_assemble_context` / `ContextService.assemble` | Yes — over requested scopes (ACL + clearance + purpose) | Yes — **only if** `query.strip()` is non-empty |
| `POST /v1/context:retrieve` / `CaasClient.retrieve` | Yes | No (durable scopes only) |
| `POST /v1/knowledge/search` / `caas_search_knowledge` | No | Yes — mode `hybrid` \| `bm25` \| `keyword` \| `semantic` |
| Working / profile / episode list / kill-caps alone | No | No |
| Knowledge `ingest_document` | No | Index **upsert** only (projection); no query |
| Outbox worker (Postgres) | No | Embedding / graph projection from durable writes |

**Assemble order** (char budget): working → profile → durable → episodic → knowledge → (optional) operational. Empty `query` still loads working/profile/episodes and runs durable search with no tokens (empty hit set on lexical backends); knowledge search is skipped.

**Modes:** `hybrid` = RRF fusion of BM25 + keyword + semantic (local or RediSearch/HNSW). Details: [docs/REDIS.md](docs/REDIS.md), [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Assistant samples (read + write)

```bash
pip install -e '.[dev]'
python examples/personal_assistant.py      # private memory
python examples/team_assistant.py          # shared team + grants
python examples/organization_assistant.py  # org policy + clearance
python examples/assistants_promotion_flow.py
```

HTTP: start `CAAS_UNSAFE_DEV_HEADERS=1 caas-api --host 127.0.0.1 --port 8080`, then `bash examples/http/assistants_curl.sh`.

## Local development

### SQLite (unit tests / tiny demos)

```bash
pip install -e '.[dev]'
pytest -q
python examples/multiscope_demo.py
CAAS_UNSAFE_DEV_HEADERS=1 uvicorn caas.multiscope_api:app --host 127.0.0.1 --port 8080
```

### PostgreSQL + pgvector (recommended)

```bash
docker compose up -d postgres
export CAAS_DATABASE_URL=postgresql://caas:caas@127.0.0.1:5432/caas
pip install -e '.[dev,postgres,mcp]'
pytest -q
python examples/postgres_demo.py
caas-worker --once
CAAS_UNSAFE_DEV_HEADERS=1 caas-api --host 127.0.0.1 --port 8080
CAAS_BASE_URL=http://127.0.0.1:8080 CAAS_TENANT=acme CAAS_SUBJECT=alice caas-mcp
```

### Redis (sidecar or native SoR)

```bash
docker compose up -d redis
pip install -e '.[dev,redis]'

# Sidecar: working memory + RediSearch knowledge index (SQLite/Postgres still durable SoR)
export CAAS_REDIS_URL=redis://127.0.0.1:6379/0

# Native: full context/memory layer on Redis (scopes, profile, episodes, knowledge meta, ops)
export CAAS_DATABASE_URL=redis://127.0.0.1:6379/0
python examples/redis_memory_demo.py
```

Knowledge search modes: `hybrid` | `bm25` | `keyword` | `semantic`. See [docs/REDIS.md](docs/REDIS.md).

## Multi-scope assistants (v0.5)

Personal, team, project, organization, agent, and task memory with tenant isolation, explicit grants, purpose/classification controls, versioning, promotion, provenance manifests, outbox → pgvector, and a temporal property graph. Use `caas.CaasClient` or `caas-mcp` from agents.

The earlier `caas.api` is legacy. Prefer `caas.multiscope_api`. Neither API is production hardened.

## Status

Reference foundation, **not production ready**. Remaining work: enterprise SSO/OIDC, forced RLS app roles, real embedding models, source connectors, consent/erasure, adversarial tests.

## Repository

GitHub: https://github.com/letslego/Caas

**Important:** Never commit credentials or enterprise data to this public repository. Never enable `CAAS_UNSAFE_DEV_HEADERS` on a public network.
