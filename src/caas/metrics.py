"""Governed metrics plane: canonical KPI / measure definitions.

Stores definitions (not time-series values) with classification, purpose,
versioning, and kill-switch gated writes — so agents cite approved formulas.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from .multiscope import LEVELS, Denied, Principal

KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")


def utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_dump(value: Any) -> str:
    return json.dumps(value if value is not None else [])


def _json_load(raw: Any) -> Any:
    if raw is None:
        return []
    if isinstance(raw, (list, dict)):
        return raw
    return json.loads(raw)


def _assert_catalog_access(p: Principal, classification: str, purpose: str) -> None:
    if purpose not in p.purposes:
        raise Denied("Purpose denied")
    if classification not in LEVELS:
        raise Denied("Invalid classification")
    if LEVELS.get(p.clearance, -1) < LEVELS[classification]:
        raise Denied("Classification denied")


def _row_metric(r: Any) -> dict[str, Any]:
    return {
        "id": r["id"],
        "tenant": r["tenant"],
        "key": r["key"],
        "name": r["name"],
        "description": r["description"],
        "formula": r["formula"],
        "unit": r["unit"],
        "grain": r["grain"],
        "dimensions": _json_load(r["dimensions"]),
        "owner": r["owner"],
        "classification": r["classification"],
        "purpose": r["purpose"],
        "status": r["status"],
        "version": int(r["version"]),
        "source": r["source"],
        "created_by": r["created_by"],
        "created_at": str(r["created_at"]),
        "updated_at": str(r["updated_at"]),
    }


class MetricsMixin:
    """Expects SQL layer helpers + ``assert_writes_allowed`` from OpsMixin."""

    def upsert_metric(
        self,
        p: Principal,
        key: str,
        name: str,
        description: str,
        formula: str,
        *,
        unit: str | None = None,
        grain: str | None = None,
        dimensions: list[str] | None = None,
        classification: str = "internal",
        purpose: str = "assistant",
        source: str = "catalog",
    ) -> dict[str, Any]:
        self.assert_writes_allowed(p)
        if not KEY_RE.match(key or ""):
            raise ValueError("key must be snake_case slug (2–64 chars)")
        if not name.strip() or not description.strip() or not formula.strip():
            raise ValueError("name/description/formula required")
        _assert_catalog_access(p, classification, purpose)
        existing = self._layer_fetchone(
            "SELECT * FROM metric_definitions WHERE tenant=? AND key=?",
            (p.tenant, key),
        )
        now = utc()
        if existing:
            _assert_catalog_access(p, existing["classification"], purpose)
            new_ver = int(existing["version"]) + 1
            self._layer_execute(
                """UPDATE metric_definitions SET
                     name=?, description=?, formula=?, unit=?, grain=?, dimensions=?,
                     classification=?, purpose=?, status='active', version=?, source=?,
                     updated_at=?
                   WHERE id=? AND version=?""",
                (
                    name,
                    description,
                    formula,
                    unit,
                    grain,
                    _json_dump(dimensions or []),
                    classification,
                    purpose,
                    new_ver,
                    source,
                    now,
                    existing["id"],
                    int(existing["version"]),
                ),
            )
            mid = existing["id"]
            version = new_ver
        else:
            mid = uuid.uuid4().hex
            version = 1
            self._layer_execute(
                """INSERT INTO metric_definitions(
                     id, tenant, key, name, description, formula, unit, grain, dimensions,
                     owner, classification, purpose, status, version, source,
                     created_by, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    mid,
                    p.tenant,
                    key,
                    name,
                    description,
                    formula,
                    unit,
                    grain,
                    _json_dump(dimensions or []),
                    p.subject,
                    classification,
                    purpose,
                    "active",
                    1,
                    source,
                    p.subject,
                    now,
                    now,
                ),
            )
        snapshot = {
            "key": key,
            "name": name,
            "description": description,
            "formula": formula,
            "unit": unit,
            "grain": grain,
            "dimensions": dimensions or [],
            "classification": classification,
            "purpose": purpose,
            "source": source,
        }
        self._layer_execute(
            """INSERT INTO metric_revisions(id, version, snapshot, actor, at)
               VALUES(?,?,?,?,?)""",
            (mid, version, _json_dump(snapshot), p.subject, now),
        )
        self._layer_commit()
        return self.get_metric(p, mid, purpose=purpose)

    def get_metric(
        self, p: Principal, metric_id_or_key: str, *, purpose: str = "assistant"
    ) -> dict[str, Any]:
        row = self._layer_fetchone(
            """SELECT * FROM metric_definitions
               WHERE tenant=? AND status='active' AND (id=? OR key=?)""",
            (p.tenant, metric_id_or_key, metric_id_or_key),
        )
        if not row:
            raise Denied("Metric not found or denied")
        _assert_catalog_access(p, row["classification"], purpose)
        return _row_metric(row)

    def revise_metric(
        self,
        p: Principal,
        metric_id: str,
        expected_version: int,
        *,
        name: str | None = None,
        description: str | None = None,
        formula: str | None = None,
        unit: str | None = None,
        grain: str | None = None,
        dimensions: list[str] | None = None,
        classification: str | None = None,
        purpose: str | None = None,
        source: str | None = None,
        deprecate: bool = False,
    ) -> dict[str, Any]:
        self.assert_writes_allowed(p)
        row = self._layer_fetchone(
            "SELECT * FROM metric_definitions WHERE tenant=? AND id=? AND status='active'",
            (p.tenant, metric_id),
        )
        if not row:
            raise Denied("Metric not found or denied")
        purpose_use = purpose or row["purpose"]
        _assert_catalog_access(p, row["classification"], purpose_use)
        if int(row["version"]) != int(expected_version):
            from .multiscope import Conflict

            raise Conflict("version mismatch")
        cls = classification or row["classification"]
        _assert_catalog_access(p, cls, purpose_use)
        now = utc()
        new_ver = int(row["version"]) + 1
        status = "deprecated" if deprecate else "active"
        if dimensions is not None:
            dims = _json_dump(dimensions)
        elif isinstance(row["dimensions"], str):
            dims = row["dimensions"]
        else:
            dims = _json_dump(row["dimensions"])
        self._layer_execute(
            """UPDATE metric_definitions SET
                 name=?, description=?, formula=?, unit=?, grain=?, dimensions=?,
                 classification=?, purpose=?, status=?, version=?, source=?, updated_at=?
               WHERE id=? AND version=?""",
            (
                name if name is not None else row["name"],
                description if description is not None else row["description"],
                formula if formula is not None else row["formula"],
                unit if unit is not None else row["unit"],
                grain if grain is not None else row["grain"],
                dims,
                cls,
                purpose_use,
                status,
                new_ver,
                source if source is not None else row["source"],
                now,
                metric_id,
                int(expected_version),
            ),
        )
        snapshot = {
            "name": name if name is not None else row["name"],
            "description": description if description is not None else row["description"],
            "formula": formula if formula is not None else row["formula"],
            "status": status,
        }
        self._layer_execute(
            """INSERT INTO metric_revisions(id, version, snapshot, actor, at)
               VALUES(?,?,?,?,?)""",
            (metric_id, new_ver, _json_dump(snapshot), p.subject, now),
        )
        self._layer_commit()
        if status == "deprecated":
            return {"id": metric_id, "status": "deprecated", "version": new_ver}
        return self.get_metric(p, metric_id, purpose=purpose_use)

    def search_metrics(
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
        qfold = query.casefold()
        rows = self._layer_fetchall(
            """SELECT * FROM metric_definitions
               WHERE tenant=? AND status='active' AND purpose=?""",
            (p.tenant, purpose),
        )
        scored: list[tuple[float, dict[str, Any]]] = []
        for r in rows:
            if LEVELS.get(p.clearance, -1) < LEVELS[r["classification"]]:
                continue
            m = _row_metric(r)
            blob = " ".join(
                [
                    m["key"],
                    m["name"],
                    m["description"],
                    m["formula"],
                    " ".join(m["dimensions"] if isinstance(m["dimensions"], list) else []),
                ]
            ).casefold()
            if words and not any(w in blob for w in words):
                if m["key"].casefold() not in words and m["key"].casefold() not in qfold:
                    continue
            score = 0.0
            if m["key"].casefold() in words or m["key"].casefold() == qfold.strip():
                score += 100.0
            if m["key"].casefold() in qfold:
                score += 20.0
            score += float(sum(blob.count(w) for w in words))
            if m["name"].casefold() in qfold or qfold in m["name"].casefold():
                score += 10.0
            if score > 0 or not words:
                scored.append((score if score > 0 else 0.1, m))
        scored.sort(key=lambda t: t[0], reverse=True)
        out = []
        for score, m in scored[:limit]:
            m = dict(m)
            m["score"] = round(score, 4)
            out.append(m)
        return out

    def resolve_metrics(
        self, p: Principal, query: str, *, limit: int = 5, purpose: str = "assistant"
    ) -> list[dict[str, Any]]:
        """Assemble helper: top matching active metrics for a query."""
        if not query.strip():
            return []
        return self.search_metrics(p, query, limit=limit, purpose=purpose)
