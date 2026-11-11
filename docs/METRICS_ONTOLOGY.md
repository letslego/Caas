# Governed metrics & ontology

Catalog planes so agents cite **approved KPI definitions** and a **controlled vocabulary**, under the same classification × purpose × kill-switch controls as durable memory.

## Metrics

Canonical measure definitions (not time-series values):

| Field | Role |
|---|---|
| `key` | Stable snake_case slug (unique per tenant) |
| `name` / `description` / `formula` | Human-facing definition |
| `unit` / `grain` / `dimensions` | Semantic grain |
| `classification` / `purpose` | Governance floor |
| `version` + `metric_revisions` | Optimistic concurrency + history |

**APIs:** `POST /v1/metrics` · `GET /v1/metrics/{id}` · `PATCH /v1/metrics/{id}` · `POST /v1/metrics:search`

Writes require kill switch clear, `purpose ∈ principal.purposes`, and `clearance ≥ classification`. Reads filter the same way.

## Ontology

Concepts, preferred terms / synonyms, and typed relations:

| Relation | Meaning |
|---|---|
| `is_a` | Taxonomy parent |
| `part_of` | Composition |
| `synonym_of` | Equivalence |
| `related_to` | Soft link |
| `measures` | Concept → metric concept |
| `dimension_of` | Dimension → measure |
| `defined_by` | Provenance |

**APIs:** `POST /v1/ontology/concepts` · `GET /v1/ontology/concepts/{id}` · `POST /v1/ontology/terms` · `POST /v1/ontology/relate` · `POST /v1/ontology:search`

`expand_query_terms(query)` returns preferred labels + synonyms for retrieve boost.

## Assemble

`POST /v1/context:assemble` includes metrics and ontology sections by default (`include_metrics`, `include_ontology`). Pack order:

`working → profile → durable → metrics → ontology → episodic → knowledge → operational`

Manifest scopes: `metrics/{key}`, `ontology/{key}`.

## Storage

Durable SoR tables in SQLite/Postgres (`layers_sql.py` / `schema.sql`) with tenant RLS on Postgres. Graph projection of concepts/metrics is a follow-on (same outbox pattern as memories).
