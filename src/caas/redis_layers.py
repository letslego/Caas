"""Redis-backed context planes: profile, episodic, knowledge meta, operational.

Implements the same ``execute`` / ``fetchone`` / ``fetchall`` / ``commit`` surface
that ``ContextService`` mixins expect (SQL with ``?`` placeholders), mapped onto
Redis keys under the tenant hard wall::

    caas:m:{tenant}:profile:{subject}           HASH  field=key → JSON fact
    caas:m:{tenant}:profile:rev:{subject}       STRING revision
    caas:m:{tenant}:episode:{id}                HASH
    caas:m:{tenant}:episodes:{subject}          ZSET  score=at_ms → episode_id
    caas:m:{tenant}:kdoc:{id}                   HASH
    caas:m:{tenant}:kchunk:{id}                 HASH
    caas:m:{tenant}:kdoc:chunks:{doc_id}        ZSET  score=ordinal → chunk_id
    caas:m:{tenant}:kdocs                       SET   document ids
    caas:m:{tenant}:caps:{scope}:{scope_id}     HASH
    caas:m:{tenant}:kill                        HASH
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any


def _norm(sql: str) -> str:
    return " ".join(sql.split()).lower()


def _at_ms(iso: str) -> float:
    try:
        dt = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        return dt.timestamp() * 1000.0
    except Exception:
        return time.time() * 1000.0


class RedisLayers:
    """SQL-shaped adapter over Redis for Memlayer context planes."""

    def __init__(self, client: Any, *, key_prefix: str = "caas:m:"):
        self.client = client
        self.key_prefix = key_prefix
        self._last_rows: list[dict[str, Any]] = []
        self._last_one: dict[str, Any] | None = None

    def _p(self, tenant: str, *parts: str) -> str:
        return self.key_prefix + tenant + ":" + ":".join(parts)

    def commit(self) -> None:
        return None

    def execute(self, sql: str, params: tuple = ()) -> None:
        self._dispatch(sql, params, fetch="none")

    def fetchone(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        self._dispatch(sql, params, fetch="one")
        return self._last_one

    def fetchall(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        self._dispatch(sql, params, fetch="all")
        return list(self._last_rows)

    def _dispatch(self, sql: str, params: tuple, *, fetch: str) -> None:
        n = _norm(sql)
        self._last_one = None
        self._last_rows = []

        if "from profile_revisions" in n and n.startswith("select"):
            tenant, subject = params[0], params[1]
            raw = self.client.get(self._p(tenant, "profile:rev", subject))
            if raw is not None:
                self._last_one = {"revision": int(raw)}
            return

        if "from profile_facts" in n and n.startswith("select"):
            tenant, subject = params[0], params[1]
            data = self.client.hgetall(self._p(tenant, "profile", subject)) or {}
            rows = []
            for key, raw in data.items():
                fact = json.loads(raw)
                rows.append(
                    {
                        "key": key,
                        "type": fact.get("type", "string"),
                        "value": fact.get("value", ""),
                        "revision": int(fact.get("revision", 0)),
                        "updated_at": fact.get("updated_at", ""),
                    }
                )
            self._last_rows = rows
            return

        if "into profile_revisions" in n:
            tenant, subject, revision = params[0], params[1], int(params[2])
            self.client.set(self._p(tenant, "profile:rev", subject), revision)
            return

        if "into profile_facts" in n:
            tenant, subject, key, type_, value, revision, updated_at = params
            self.client.hset(
                self._p(tenant, "profile", subject),
                key,
                json.dumps(
                    {
                        "type": type_,
                        "value": value,
                        "revision": int(revision),
                        "updated_at": updated_at,
                    },
                    separators=(",", ":"),
                ),
            )
            return

        if n.startswith("delete from profile_facts"):
            tenant, subject, key = params[0], params[1], params[2]
            self.client.hdel(self._p(tenant, "profile", subject), key)
            return

        if "into episodes" in n:
            eid, tenant, subject, kind, title, detail, at, attrs = params
            self.client.hset(
                self._p(tenant, "episode", eid),
                mapping={
                    "id": eid,
                    "tenant": tenant,
                    "subject": subject,
                    "kind": kind,
                    "title": title,
                    "detail": detail,
                    "at": at,
                    "attrs": attrs if isinstance(attrs, str) else json.dumps(attrs),
                },
            )
            self.client.zadd(self._p(tenant, "episodes", subject), {eid: _at_ms(at)})
            return

        if "from episodes" in n and n.startswith("select"):
            tenant, subject, limit = params[0], params[1], int(params[2])
            ids = self.client.zrevrange(self._p(tenant, "episodes", subject), 0, limit - 1) or []
            rows = []
            for eid in ids:
                data = self.client.hgetall(self._p(tenant, "episode", eid)) or {}
                if data:
                    rows.append(dict(data))
            self._last_rows = rows
            return

        if "from kill_switches" in n and n.startswith("select"):
            (tenant,) = params
            data = self.client.hgetall(self._p(tenant, "kill")) or {}
            if data:
                self._last_one = {
                    "engaged": data.get("engaged", "0"),
                    "reason": data.get("reason", ""),
                    "updated_at": data.get("updated_at"),
                    "updated_by": data.get("updated_by"),
                }
            return

        if "into kill_switches" in n:
            tenant, engaged, reason, updated_at, updated_by = params
            self.client.hset(
                self._p(tenant, "kill"),
                mapping={
                    "engaged": str(int(engaged)),
                    "reason": reason,
                    "updated_at": updated_at,
                    "updated_by": updated_by,
                },
            )
            return

        if "from control_caps" in n and n.startswith("select"):
            tenant, scope, scope_id = params[0], params[1], params[2]
            data = self.client.hgetall(self._p(tenant, "caps", scope, scope_id)) or {}
            if data:
                self._last_one = {
                    "tenant": tenant,
                    "scope": scope,
                    "scope_id": scope_id,
                    "max_steps": _maybe_int(data.get("max_steps")),
                    "max_spend_micros": _maybe_int(data.get("max_spend_micros")),
                    "steps": int(data.get("steps") or 0),
                    "spend_micros": int(data.get("spend_micros") or 0),
                }
            return

        if "into control_caps" in n:
            (
                tenant,
                scope,
                scope_id,
                max_steps,
                max_spend_micros,
                steps,
                spend_micros,
            ) = params
            key = self._p(tenant, "caps", scope, scope_id)
            existing = self.client.hgetall(key) or {}
            # Mixins pass the full row; ON CONFLICT updates a subset.
            # set_caps updates max_* only → keep existing counters when present.
            # record_usage updates steps/spend → keep existing max_* when present.
            if "steps=excluded.steps" in n:
                mapping = {
                    "max_steps": existing.get(
                        "max_steps",
                        "" if max_steps is None else str(max_steps),
                    ),
                    "max_spend_micros": existing.get(
                        "max_spend_micros",
                        "" if max_spend_micros is None else str(max_spend_micros),
                    ),
                    "steps": str(int(steps)),
                    "spend_micros": str(int(spend_micros)),
                }
            else:
                mapping = {
                    "max_steps": "" if max_steps is None else str(max_steps),
                    "max_spend_micros": ""
                    if max_spend_micros is None
                    else str(max_spend_micros),
                    "steps": existing.get("steps", str(int(steps))),
                    "spend_micros": existing.get(
                        "spend_micros", str(int(spend_micros))
                    ),
                }
            self.client.hset(key, mapping=mapping)
            return

        if "into knowledge_documents" in n:
            doc_id, tenant, title, source, visibility, owner, created_at = params
            self.client.hset(
                self._p(tenant, "kdoc", doc_id),
                mapping={
                    "id": doc_id,
                    "tenant": tenant,
                    "title": title,
                    "source": source,
                    "visibility": visibility,
                    "owner": owner or "",
                    "created_at": created_at,
                },
            )
            self.client.sadd(self._p(tenant, "kdocs"), doc_id)
            return

        if "into knowledge_chunks" in n:
            cid, document_id, tenant, ordinal, content = params
            self.client.hset(
                self._p(tenant, "kchunk", cid),
                mapping={
                    "id": cid,
                    "document_id": document_id,
                    "tenant": tenant,
                    "ordinal": str(int(ordinal)),
                    "content": content,
                },
            )
            self.client.zadd(
                self._p(tenant, "kdoc:chunks", document_id), {cid: int(ordinal)}
            )
            return

        if "from knowledge_chunks" in n and "join knowledge_documents" in n:
            (tenant,) = params
            doc_ids = self.client.smembers(self._p(tenant, "kdocs")) or set()
            rows = []
            for doc_id in doc_ids:
                doc = self.client.hgetall(self._p(tenant, "kdoc", doc_id)) or {}
                if not doc:
                    continue
                chunk_ids = (
                    self.client.zrange(self._p(tenant, "kdoc:chunks", doc_id), 0, -1)
                    or []
                )
                for cid in chunk_ids:
                    ch = self.client.hgetall(self._p(tenant, "kchunk", cid)) or {}
                    if not ch:
                        continue
                    rows.append(
                        {
                            "id": cid,
                            "content": ch.get("content", ""),
                            "ordinal": int(ch.get("ordinal", 0)),
                            "document_id": doc_id,
                            "title": doc.get("title", ""),
                            "source": doc.get("source", ""),
                            "visibility": doc.get("visibility", "tenant"),
                            "owner": doc.get("owner") or None,
                        }
                    )
            self._last_rows = rows
            return

        raise NotImplementedError(f"RedisLayers: unsupported SQL: {sql[:120]}...")


def _maybe_int(v: Any) -> int | None:
    if v is None or v == "":
        return None
    try:
        return int(v)
    except Exception:
        return None
