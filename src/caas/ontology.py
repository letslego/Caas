"""Ontology plane: governed concepts, preferred terms, synonyms, and relations.

Controlled vocabulary for agents — preferred labels, definitions, and links
such as is_a / part_of / synonym_of / measures. Classification × purpose gated.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from .multiscope import LEVELS, Denied, Principal

KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
RELATIONS = frozenset(
    {"is_a", "part_of", "synonym_of", "related_to", "measures", "dimension_of", "defined_by"}
)
CONCEPT_TYPES = frozenset(
    {"entity", "process", "metric", "dimension", "event", "policy", "other"}
)


def utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_dump(value: Any) -> str:
    return json.dumps(value if value is not None else {})


def _json_load(raw: Any) -> Any:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    return json.loads(raw)


def _assert_catalog_access(p: Principal, classification: str, purpose: str) -> None:
    if purpose not in p.purposes:
        raise Denied("Purpose denied")
    if classification not in LEVELS:
        raise Denied("Invalid classification")
    if LEVELS.get(p.clearance, -1) < LEVELS[classification]:
        raise Denied("Classification denied")


def _row_concept(r: Any, terms: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "id": r["id"],
        "tenant": r["tenant"],
        "key": r["key"],
        "preferred_label": r["preferred_label"],
        "definition": r["definition"],
        "concept_type": r["concept_type"],
        "classification": r["classification"],
        "purpose": r["purpose"],
        "status": r["status"],
        "version": int(r["version"]),
        "owner": r["owner"],
        "source": r["source"],
        "created_by": r["created_by"],
        "created_at": str(r["created_at"]),
        "updated_at": str(r["updated_at"]),
        "terms": terms or [],
    }


class OntologyMixin:
    def upsert_concept(
        self,
        p: Principal,
        key: str,
        preferred_label: str,
        definition: str,
        *,
        concept_type: str = "entity",
        classification: str = "internal",
        purpose: str = "assistant",
        source: str = "ontology",
        synonyms: list[str] | None = None,
    ) -> dict[str, Any]:
        self.assert_writes_allowed(p)
        if not KEY_RE.match(key or ""):
            raise ValueError("key must be snake_case slug (2–64 chars)")
        if concept_type not in CONCEPT_TYPES:
            raise ValueError(f"concept_type must be one of {sorted(CONCEPT_TYPES)}")
        if not preferred_label.strip() or not definition.strip():
            raise ValueError("preferred_label/definition required")
        _assert_catalog_access(p, classification, purpose)
        existing = self._layer_fetchone(
            "SELECT * FROM ontology_concepts WHERE tenant=? AND key=?",
            (p.tenant, key),
        )
        now = utc()
        if existing:
            _assert_catalog_access(p, existing["classification"], purpose)
            new_ver = int(existing["version"]) + 1
            self._layer_execute(
                """UPDATE ontology_concepts SET
                     preferred_label=?, definition=?, concept_type=?,
                     classification=?, purpose=?, status='active', version=?,
                     source=?, updated_at=?
                   WHERE id=? AND version=?""",
                (
                    preferred_label,
                    definition,
                    concept_type,
                    classification,
                    purpose,
                    new_ver,
                    source,
                    now,
                    existing["id"],
                    int(existing["version"]),
                ),
            )
            cid = existing["id"]
        else:
            cid = uuid.uuid4().hex
            self._layer_execute(
                """INSERT INTO ontology_concepts(
                     id, tenant, key, preferred_label, definition, concept_type,
                     classification, purpose, status, version, owner, source,
                     created_by, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    cid,
                    p.tenant,
                    key,
                    preferred_label,
                    definition,
                    concept_type,
                    classification,
                    purpose,
                    "active",
                    1,
                    p.subject,
                    source,
                    p.subject,
                    now,
                    now,
                ),
            )
            # Preferred term row
            self._layer_execute(
                """INSERT INTO ontology_terms(
                     id, tenant, concept_id, term, lang, is_preferred, status)
                   VALUES(?,?,?,?,?,?,?)""",
                (uuid.uuid4().hex, p.tenant, cid, preferred_label, "en", 1, "active"),
            )
        for syn in synonyms or []:
            syn = syn.strip()
            if not syn:
                continue
            self._add_term_row(p.tenant, cid, syn, is_preferred=False)
        self._layer_commit()
        return self.get_concept(p, cid, purpose=purpose)

    def _add_term_row(
        self, tenant: str, concept_id: str, term: str, *, is_preferred: bool
    ) -> str:
        # Deduplicate case-insensitively
        existing = self._layer_fetchone(
            """SELECT id FROM ontology_terms
               WHERE tenant=? AND concept_id=? AND lower(term)=lower(?) AND status='active'""",
            (tenant, concept_id, term),
        )
        if existing:
            return existing["id"]
        tid = uuid.uuid4().hex
        self._layer_execute(
            """INSERT INTO ontology_terms(
                 id, tenant, concept_id, term, lang, is_preferred, status)
               VALUES(?,?,?,?,?,?,?)""",
            (tid, tenant, concept_id, term, "en", 1 if is_preferred else 0, "active"),
        )
        return tid

    def add_term(
        self,
        p: Principal,
        concept_id: str,
        term: str,
        *,
        is_preferred: bool = False,
        lang: str = "en",
        purpose: str = "assistant",
    ) -> dict[str, Any]:
        self.assert_writes_allowed(p)
        if not term.strip():
            raise ValueError("term required")
        concept = self._layer_fetchone(
            "SELECT * FROM ontology_concepts WHERE tenant=? AND id=? AND status='active'",
            (p.tenant, concept_id),
        )
        if not concept:
            raise Denied("Concept not found or denied")
        _assert_catalog_access(p, concept["classification"], purpose)
        tid = self._add_term_row(p.tenant, concept_id, term.strip(), is_preferred=is_preferred)
        if is_preferred:
            self._layer_execute(
                """UPDATE ontology_terms SET is_preferred=0
                   WHERE tenant=? AND concept_id=? AND id<>?""",
                (p.tenant, concept_id, tid),
            )
            self._layer_execute(
                """UPDATE ontology_terms SET is_preferred=1, lang=? WHERE id=?""",
                (lang, tid),
            )
            self._layer_execute(
                """UPDATE ontology_concepts SET preferred_label=?, updated_at=? WHERE id=?""",
                (term.strip(), utc(), concept_id),
            )
        self._layer_commit()
        return {"id": tid, "concept_id": concept_id, "term": term.strip(), "is_preferred": is_preferred}

    def relate_concepts(
        self,
        p: Principal,
        src_key: str,
        relation: str,
        dst_key: str,
        *,
        attrs: dict[str, Any] | None = None,
        purpose: str = "assistant",
    ) -> dict[str, Any]:
        self.assert_writes_allowed(p)
        if relation not in RELATIONS:
            raise ValueError(f"relation must be one of {sorted(RELATIONS)}")
        src = self._layer_fetchone(
            "SELECT * FROM ontology_concepts WHERE tenant=? AND key=? AND status='active'",
            (p.tenant, src_key),
        )
        dst = self._layer_fetchone(
            "SELECT * FROM ontology_concepts WHERE tenant=? AND key=? AND status='active'",
            (p.tenant, dst_key),
        )
        if not src or not dst:
            raise Denied("Concept not found or denied")
        _assert_catalog_access(p, src["classification"], purpose)
        _assert_catalog_access(p, dst["classification"], purpose)
        rid = uuid.uuid4().hex
        now = utc()
        self._layer_execute(
            """INSERT INTO ontology_relations(
                 id, tenant, src_concept_id, relation, dst_concept_id, attrs,
                 status, version, valid_from, valid_to)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                rid,
                p.tenant,
                src["id"],
                relation,
                dst["id"],
                _json_dump(attrs or {}),
                "active",
                1,
                now,
                None,
            ),
        )
        self._layer_commit()
        return {
            "id": rid,
            "src_key": src_key,
            "relation": relation,
            "dst_key": dst_key,
            "attrs": attrs or {},
            "valid_from": now,
        }

    def _terms_for(self, tenant: str, concept_id: str) -> list[dict[str, Any]]:
        rows = self._layer_fetchall(
            """SELECT id, term, lang, is_preferred FROM ontology_terms
               WHERE tenant=? AND concept_id=? AND status='active'""",
            (tenant, concept_id),
        )
        return [
            {
                "id": r["id"],
                "term": r["term"],
                "lang": r["lang"],
                "is_preferred": r["is_preferred"] in (True, 1, "1"),
            }
            for r in rows
        ]

    def get_concept(
        self, p: Principal, key_or_id: str, *, purpose: str = "assistant"
    ) -> dict[str, Any]:
        row = self._layer_fetchone(
            """SELECT * FROM ontology_concepts
               WHERE tenant=? AND status='active' AND (id=? OR key=?)""",
            (p.tenant, key_or_id, key_or_id),
        )
        if not row:
            raise Denied("Concept not found or denied")
        _assert_catalog_access(p, row["classification"], purpose)
        concept = _row_concept(row, self._terms_for(p.tenant, row["id"]))
        rels = self._layer_fetchall(
            """SELECT r.id, r.relation, r.attrs, r.valid_from, r.valid_to,
                      s.key AS src_key, d.key AS dst_key
               FROM ontology_relations r
               JOIN ontology_concepts s ON s.id = r.src_concept_id
               JOIN ontology_concepts d ON d.id = r.dst_concept_id
               WHERE r.tenant=? AND r.status='active'
                 AND (r.src_concept_id=? OR r.dst_concept_id=?)""",
            (p.tenant, row["id"], row["id"]),
        )
        concept["relations"] = [
            {
                "id": r["id"],
                "relation": r["relation"],
                "src_key": r["src_key"],
                "dst_key": r["dst_key"],
                "attrs": _json_load(r["attrs"]),
                "valid_from": str(r["valid_from"]) if r["valid_from"] else None,
                "valid_to": str(r["valid_to"]) if r["valid_to"] else None,
            }
            for r in rels
        ]
        return concept

    def search_ontology(
        self,
        p: Principal,
        query: str,
        *,
        limit: int = 10,
        purpose: str = "assistant",
    ) -> list[dict[str, Any]]:
        if purpose not in p.purposes:
            raise Denied("Purpose denied")
        if not 1 <= limit <= 50:
            raise ValueError("limit out of range")
        from .search import tokenize

        words = tokenize(query)
        q = query.casefold().strip()
        concepts = self._layer_fetchall(
            """SELECT * FROM ontology_concepts
               WHERE tenant=? AND status='active' AND purpose=?""",
            (p.tenant, purpose),
        )
        scored: list[tuple[float, dict[str, Any]]] = []
        for r in concepts:
            if LEVELS.get(p.clearance, -1) < LEVELS[r["classification"]]:
                continue
            terms = self._terms_for(p.tenant, r["id"])
            term_blob = " ".join(t["term"] for t in terms).casefold()
            blob = f"{r['key']} {r['preferred_label']} {r['definition']} {term_blob}".casefold()
            if words and not any(w in blob for w in words):
                if r["key"].casefold() not in words and r["key"].casefold() not in q:
                    continue
            score = 0.0
            if r["key"].casefold() in words or r["key"].casefold() == q:
                score += 100.0
            if any(t["term"].casefold() == q or t["term"].casefold() in words for t in terms):
                score += 50.0
            score += float(sum(blob.count(w) for w in words))
            if score > 0 or not words:
                c = _row_concept(r, terms)
                c["score"] = round(score if score > 0 else 0.1, 4)
                scored.append((c["score"], c))
        scored.sort(key=lambda t: t[0], reverse=True)
        return [c for _, c in scored[:limit]]

    def expand_query_terms(self, p: Principal, query: str, *, purpose: str = "assistant") -> list[str]:
        """Return preferred labels + synonyms matching query tokens (for retrieve boost)."""
        hits = self.search_ontology(p, query, limit=8, purpose=purpose)
        out: list[str] = []
        seen: set[str] = set()
        for h in hits:
            for t in [h["preferred_label"], *[x["term"] for x in h.get("terms") or []]]:
                key = t.casefold()
                if key not in seen:
                    seen.add(key)
                    out.append(t)
        return out
