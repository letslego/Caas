-- CaaS PostgreSQL + pgvector schema (reference). Apply via caas.postgres.migrate().
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS scopes (
  tenant TEXT NOT NULL,
  kind TEXT NOT NULL,
  id TEXT NOT NULL,
  owner TEXT NOT NULL,
  classification TEXT NOT NULL,
  PRIMARY KEY (tenant, kind, id)
);

CREATE TABLE IF NOT EXISTS grants (
  tenant TEXT NOT NULL,
  kind TEXT NOT NULL,
  scope_id TEXT NOT NULL,
  subject TEXT NOT NULL,
  permission TEXT NOT NULL,
  PRIMARY KEY (tenant, kind, scope_id, subject, permission)
);

CREATE TABLE IF NOT EXISTS memories (
  id TEXT PRIMARY KEY,
  tenant TEXT NOT NULL,
  kind TEXT NOT NULL,
  scope_id TEXT NOT NULL,
  content TEXT NOT NULL,
  source TEXT NOT NULL,
  memory_type TEXT NOT NULL,
  classification TEXT NOT NULL,
  purpose TEXT NOT NULL,
  version INTEGER NOT NULL,
  status TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL,
  origin_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_memories_scope
  ON memories (tenant, kind, scope_id, status);
CREATE INDEX IF NOT EXISTS idx_memories_purpose
  ON memories (tenant, purpose, status);

CREATE TABLE IF NOT EXISTS revisions (
  id TEXT NOT NULL,
  version INTEGER NOT NULL,
  content TEXT NOT NULL,
  status TEXT NOT NULL,
  actor TEXT NOT NULL,
  at TIMESTAMPTZ NOT NULL,
  PRIMARY KEY (id, version)
);

CREATE TABLE IF NOT EXISTS audit (
  at TIMESTAMPTZ NOT NULL,
  tenant TEXT NOT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  resource TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_tenant_at ON audit (tenant, at DESC);

-- Durable outbox for asynchronous vector/graph projection.
CREATE TABLE IF NOT EXISTS outbox (
  id BIGSERIAL PRIMARY KEY,
  tenant TEXT NOT NULL,
  aggregate_type TEXT NOT NULL,
  aggregate_id TEXT NOT NULL,
  event_type TEXT NOT NULL,
  payload JSONB NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  processed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_outbox_pending
  ON outbox (id) WHERE processed_at IS NULL;

-- Vector projection (separate from source-of-truth memories).
CREATE TABLE IF NOT EXISTS memory_embeddings (
  memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
  tenant TEXT NOT NULL,
  kind TEXT NOT NULL,
  scope_id TEXT NOT NULL,
  purpose TEXT NOT NULL,
  classification TEXT NOT NULL,
  status TEXT NOT NULL,
  model TEXT NOT NULL,
  embedding vector(384) NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_memory_embeddings_scope
  ON memory_embeddings (tenant, kind, scope_id, purpose, status);
CREATE INDEX IF NOT EXISTS idx_memory_embeddings_hnsw
  ON memory_embeddings USING hnsw (embedding vector_cosine_ops);

-- Temporal property graph identity + versioned valid-time rows.
-- Fresh installs get v2 tables. Existing v1 DBs are upgraded by schema_graph_v2.sql.
CREATE TABLE IF NOT EXISTS graph_node_ids (
  id TEXT PRIMARY KEY,
  tenant TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS graph_nodes (
  tenant TEXT NOT NULL,
  id TEXT NOT NULL,
  version INTEGER NOT NULL,
  label TEXT NOT NULL,
  kind TEXT NOT NULL,
  attrs JSONB NOT NULL DEFAULT '{}'::jsonb,
  valid_from TIMESTAMPTZ NOT NULL,
  valid_to TIMESTAMPTZ,
  memory_id TEXT,
  created_by TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant, id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_graph_nodes_current_id
  ON graph_nodes (tenant, id) WHERE valid_to IS NULL;
CREATE INDEX IF NOT EXISTS idx_graph_nodes_tenant_label_v2
  ON graph_nodes (tenant, lower(label));
CREATE INDEX IF NOT EXISTS idx_graph_nodes_asof
  ON graph_nodes (tenant, id, valid_from, valid_to);

CREATE TABLE IF NOT EXISTS graph_edges (
  tenant TEXT NOT NULL,
  id TEXT NOT NULL,
  version INTEGER NOT NULL,
  src TEXT NOT NULL,
  dst TEXT NOT NULL,
  relation TEXT NOT NULL,
  attrs JSONB NOT NULL DEFAULT '{}'::jsonb,
  valid_from TIMESTAMPTZ NOT NULL,
  valid_to TIMESTAMPTZ,
  memory_id TEXT,
  created_by TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant, id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_graph_edges_current_id
  ON graph_edges (tenant, id) WHERE valid_to IS NULL;
CREATE INDEX IF NOT EXISTS idx_graph_edges_src_v2
  ON graph_edges (tenant, src) WHERE valid_to IS NULL;
CREATE INDEX IF NOT EXISTS idx_graph_edges_dst_v2
  ON graph_edges (tenant, dst) WHERE valid_to IS NULL;
CREATE INDEX IF NOT EXISTS idx_graph_edges_rel_v2
  ON graph_edges (tenant, relation) WHERE valid_to IS NULL;
CREATE INDEX IF NOT EXISTS idx_graph_edges_asof
  ON graph_edges (tenant, src, dst, relation, valid_from, valid_to);

-- Tenant RLS helpers. Application sets: SELECT set_config('caas.tenant', $1, true);
ALTER TABLE scopes ENABLE ROW LEVEL SECURITY;
ALTER TABLE grants ENABLE ROW LEVEL SECURITY;
ALTER TABLE memories ENABLE ROW LEVEL SECURITY;
ALTER TABLE audit ENABLE ROW LEVEL SECURITY;
ALTER TABLE outbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE memory_embeddings ENABLE ROW LEVEL SECURITY;
ALTER TABLE graph_node_ids ENABLE ROW LEVEL SECURITY;
ALTER TABLE graph_nodes ENABLE ROW LEVEL SECURITY;
ALTER TABLE graph_edges ENABLE ROW LEVEL SECURITY;

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE policyname = 'caas_tenant_scopes') THEN
    CREATE POLICY caas_tenant_scopes ON scopes
      USING (tenant = current_setting('caas.tenant', true));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE policyname = 'caas_tenant_grants') THEN
    CREATE POLICY caas_tenant_grants ON grants
      USING (tenant = current_setting('caas.tenant', true));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE policyname = 'caas_tenant_memories') THEN
    CREATE POLICY caas_tenant_memories ON memories
      USING (tenant = current_setting('caas.tenant', true));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE policyname = 'caas_tenant_audit') THEN
    CREATE POLICY caas_tenant_audit ON audit
      USING (tenant = current_setting('caas.tenant', true));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE policyname = 'caas_tenant_outbox') THEN
    CREATE POLICY caas_tenant_outbox ON outbox
      USING (tenant = current_setting('caas.tenant', true));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE policyname = 'caas_tenant_embeddings') THEN
    CREATE POLICY caas_tenant_embeddings ON memory_embeddings
      USING (tenant = current_setting('caas.tenant', true));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE policyname = 'caas_tenant_node_ids') THEN
    CREATE POLICY caas_tenant_node_ids ON graph_node_ids
      USING (tenant = current_setting('caas.tenant', true));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE policyname = 'caas_tenant_nodes') THEN
    CREATE POLICY caas_tenant_nodes ON graph_nodes
      USING (tenant = current_setting('caas.tenant', true));
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE policyname = 'caas_tenant_edges') THEN
    CREATE POLICY caas_tenant_edges ON graph_edges
      USING (tenant = current_setting('caas.tenant', true));
  END IF;
END $$;

-- Table owners bypass RLS unless FORCE ROW LEVEL SECURITY is applied for the
-- non-owner app role used in real deployments. The reference demo sets
-- caas.tenant per transaction and still filters by tenant in SQL.

-- Memlayer-aligned planes (profile / episodic / knowledge / operational)
CREATE TABLE IF NOT EXISTS profile_facts (
  tenant TEXT NOT NULL, subject TEXT NOT NULL, key TEXT NOT NULL,
  type TEXT NOT NULL, value TEXT NOT NULL, revision INTEGER NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL, PRIMARY KEY (tenant, subject, key));
CREATE TABLE IF NOT EXISTS profile_revisions (
  tenant TEXT NOT NULL, subject TEXT NOT NULL, revision INTEGER NOT NULL,
  PRIMARY KEY (tenant, subject));
CREATE TABLE IF NOT EXISTS episodes (
  id TEXT PRIMARY KEY, tenant TEXT NOT NULL, subject TEXT NOT NULL,
  kind TEXT NOT NULL, title TEXT NOT NULL, detail TEXT NOT NULL,
  at TIMESTAMPTZ NOT NULL, attrs TEXT NOT NULL DEFAULT '{}');
CREATE INDEX IF NOT EXISTS idx_episodes_subj ON episodes (tenant, subject, at DESC);
CREATE TABLE IF NOT EXISTS knowledge_documents (
  id TEXT PRIMARY KEY, tenant TEXT NOT NULL, title TEXT NOT NULL,
  source TEXT NOT NULL, visibility TEXT NOT NULL, owner TEXT,
  created_at TIMESTAMPTZ NOT NULL);
CREATE TABLE IF NOT EXISTS knowledge_chunks (
  id TEXT PRIMARY KEY, document_id TEXT NOT NULL,
  tenant TEXT NOT NULL, ordinal INTEGER NOT NULL, content TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_chunks_tenant ON knowledge_chunks (tenant, document_id);
CREATE TABLE IF NOT EXISTS control_caps (
  tenant TEXT NOT NULL, scope TEXT NOT NULL, scope_id TEXT NOT NULL,
  max_steps INTEGER, max_spend_micros INTEGER,
  steps INTEGER NOT NULL DEFAULT 0, spend_micros INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (tenant, scope, scope_id));
CREATE TABLE IF NOT EXISTS kill_switches (
  tenant TEXT PRIMARY KEY, engaged BOOLEAN NOT NULL, reason TEXT NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL, updated_by TEXT NOT NULL);

-- Governed metrics + ontology catalogs
CREATE TABLE IF NOT EXISTS metric_definitions (
  id TEXT PRIMARY KEY, tenant TEXT NOT NULL, key TEXT NOT NULL,
  name TEXT NOT NULL, description TEXT NOT NULL, formula TEXT NOT NULL,
  unit TEXT, grain TEXT, dimensions TEXT NOT NULL DEFAULT '[]',
  owner TEXT NOT NULL, classification TEXT NOT NULL, purpose TEXT NOT NULL,
  status TEXT NOT NULL, version INTEGER NOT NULL, source TEXT NOT NULL,
  created_by TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL,
  UNIQUE (tenant, key));
CREATE INDEX IF NOT EXISTS idx_metrics_tenant ON metric_definitions (tenant, status);
CREATE TABLE IF NOT EXISTS metric_revisions (
  id TEXT NOT NULL, version INTEGER NOT NULL, snapshot TEXT NOT NULL,
  actor TEXT NOT NULL, at TIMESTAMPTZ NOT NULL, PRIMARY KEY (id, version));
CREATE TABLE IF NOT EXISTS ontology_concepts (
  id TEXT PRIMARY KEY, tenant TEXT NOT NULL, key TEXT NOT NULL,
  preferred_label TEXT NOT NULL, definition TEXT NOT NULL, concept_type TEXT NOT NULL,
  classification TEXT NOT NULL, purpose TEXT NOT NULL, status TEXT NOT NULL,
  version INTEGER NOT NULL, owner TEXT NOT NULL, source TEXT NOT NULL,
  created_by TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL, updated_at TIMESTAMPTZ NOT NULL,
  UNIQUE (tenant, key));
CREATE INDEX IF NOT EXISTS idx_onto_concepts ON ontology_concepts (tenant, status);
CREATE TABLE IF NOT EXISTS ontology_terms (
  id TEXT PRIMARY KEY, tenant TEXT NOT NULL, concept_id TEXT NOT NULL,
  term TEXT NOT NULL, lang TEXT NOT NULL DEFAULT 'en',
  is_preferred BOOLEAN NOT NULL, status TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_onto_terms ON ontology_terms (tenant, concept_id);
CREATE TABLE IF NOT EXISTS ontology_relations (
  id TEXT PRIMARY KEY, tenant TEXT NOT NULL,
  src_concept_id TEXT NOT NULL, relation TEXT NOT NULL, dst_concept_id TEXT NOT NULL,
  attrs TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL, version INTEGER NOT NULL,
  valid_from TIMESTAMPTZ NOT NULL, valid_to TIMESTAMPTZ);
CREATE INDEX IF NOT EXISTS idx_onto_rels ON ontology_relations (tenant, src_concept_id);
