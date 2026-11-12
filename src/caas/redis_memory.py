"""Redis-native multi-scope durable memory (same surface as ``Memory`` / ``PostgresMemory``).

Key layout (tenant hard wall on every key)::

    caas:m:{tenant}:scope:{kind}:{scope_id}     HASH
    caas:m:{tenant}:grants:{kind}:{scope_id}    SET  members ``{subject}|{permission}``
    caas:m:{tenant}:mem:{id}                    HASH
    caas:m:{tenant}:memidx:{kind}:{scope_id}    ZSET score=created_at_ms → mem_id
    caas:m:{tenant}:rev:{id}:{version}          HASH
    caas:m:{tenant}:audit                       LIST JSON lines

Revise uses WATCH/MULTI compare-and-set on the memory HASH ``version`` field.
Search is lexical (token coverage) over scope indexes — same semantics as SQLite ``Memory``.
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from .embeddings import Embedder, default_embedder
from .multiscope import SCOPES, LEVELS, Principal, Denied, Conflict


def utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_redis():
    try:
        import redis  # noqa: F401
    except ImportError as e:
        raise ImportError(
            "redis package required; pip install 'enterprise-context-service[redis]'"
        ) from e
    import redis as redis_mod

    return redis_mod


def _created_at_ms(iso: str) -> float:
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.timestamp() * 1000.0
    except Exception:
        return time.time() * 1000.0


class RedisMemory:
    """Governed multi-scope memory backed entirely by Redis."""

    def __init__(
        self,
        url: str | None = None,
        *,
        client: Any | None = None,
        embedder: Embedder | None = None,
        key_prefix: str = "caas:m:",
    ):
        redis_mod = _require_redis()
        self._redis_mod = redis_mod
        if client is not None:
            self.client = client
            self.url = url or "redis://memory"
        else:
            dsn = url or "redis://127.0.0.1:6379/0"
            self.url = dsn
            self.client = redis_mod.Redis.from_url(dsn, decode_responses=True)
        self.embedder = embedder or default_embedder()
        self.key_prefix = key_prefix
        # Shared layer store for ContextService profile/episodes/knowledge/ops.
        from .redis_layers import RedisLayers

        self.layers = RedisLayers(self.client, key_prefix=key_prefix)

    def close(self) -> None:
        close = getattr(self.client, "close", None)
        if callable(close):
            close()

    def _p(self, tenant: str, *parts: str) -> str:
        return self.key_prefix + tenant + ":" + ":".join(parts)

    def _scope_key(self, tenant: str, kind: str, sid: str) -> str:
        return self._p(tenant, "scope", kind, sid)

    def _grants_key(self, tenant: str, kind: str, sid: str) -> str:
        return self._p(tenant, "grants", kind, sid)

    def _mem_key(self, tenant: str, mid: str) -> str:
        return self._p(tenant, "mem", mid)

    def _memidx_key(self, tenant: str, kind: str, sid: str) -> str:
        return self._p(tenant, "memidx", kind, sid)

    def _rev_key(self, tenant: str, mid: str, version: int) -> str:
        return self._p(tenant, "rev", mid, str(version))

    def _audit_key(self, tenant: str) -> str:
        return self._p(tenant, "audit")

    def log(self, p: Principal, action: str, resource: str) -> None:
        entry = json.dumps(
            {
                "at": utc(),
                "tenant": p.tenant,
                "actor": p.subject,
                "action": action,
                "resource": resource,
            },
            separators=(",", ":"),
        )
        self.client.rpush(self._audit_key(p.tenant), entry)

    def scope(self, p: Principal, kind: str, sid: str) -> dict[str, Any] | None:
        data = self.client.hgetall(self._scope_key(p.tenant, kind, sid))
        if not data:
            return None
        return {
            "tenant": p.tenant,
            "kind": kind,
            "id": sid,
            "owner": data.get("owner", ""),
            "classification": data.get("classification", "internal"),
        }

    def allowed(self, p: Principal, kind: str, sid: str, permission: str) -> bool:
        s = self.scope(p, kind, sid)
        if not s or LEVELS.get(p.clearance, -1) < LEVELS[s["classification"]]:
            return False
        if kind == "personal":
            return sid == p.subject
        if s["owner"] == p.subject:
            return True
        subjects = ["user:" + p.subject] + ["group:" + g for g in p.groups]
        members = self.client.smembers(self._grants_key(p.tenant, kind, sid)) or set()
        for subj in subjects:
            if f"{subj}|{permission}" in members or f"{subj}|admin" in members:
                return True
        return False

    def create_scope(
        self, p: Principal, kind: str, sid: str, classification: str = "internal"
    ) -> None:
        if kind not in SCOPES or classification not in LEVELS or not sid:
            raise ValueError("Invalid scope")
        if kind == "personal" and sid != p.subject:
            raise Denied("Personal scope owner mismatch")
        key = self._scope_key(p.tenant, kind, sid)
        if self.client.exists(key):
            raise Conflict("Scope exists")
        self.client.hset(
            key,
            mapping={"owner": p.subject, "classification": classification},
        )
        self.log(p, "scope.create", kind + "/" + sid)

    def grant(
        self, p: Principal, kind: str, sid: str, subject: str, permission: str
    ) -> None:
        if (
            kind == "personal"
            or permission not in {"read", "write", "admin"}
            or not subject.startswith(("user:", "group:"))
        ):
            raise ValueError("Invalid grant")
        if not self.allowed(p, kind, sid, "admin"):
            raise Denied("Grant denied")
        self.client.sadd(self._grants_key(p.tenant, kind, sid), f"{subject}|{permission}")
        self.log(p, "grant", kind + "/" + sid + "/" + subject)

    def revoke(
        self, p: Principal, kind: str, sid: str, subject: str, permission: str
    ) -> None:
        if not self.allowed(p, kind, sid, "admin"):
            raise Denied("Revoke denied")
        self.client.srem(self._grants_key(p.tenant, kind, sid), f"{subject}|{permission}")
        self.log(p, "revoke", kind + "/" + sid + "/" + subject)

    def _mem_from_hash(self, mid: str, data: dict[str, str]) -> dict[str, Any]:
        return {
            "id": mid,
            "tenant": data.get("tenant", ""),
            "kind": data.get("kind", ""),
            "scope_id": data.get("scope_id", ""),
            "content": data.get("content", ""),
            "source": data.get("source", ""),
            "memory_type": data.get("memory_type", "fact"),
            "classification": data.get("classification", "internal"),
            "purpose": data.get("purpose", "assistant"),
            "version": int(data.get("version", "1")),
            "status": data.get("status", "active"),
            "created_by": data.get("created_by", ""),
            "created_at": data.get("created_at", ""),
            "origin_id": data.get("origin_id") or None,
        }

    def write(
        self,
        p: Principal,
        kind: str,
        sid: str,
        content: str,
        source: str,
        memory_type: str = "fact",
        classification: str = "internal",
        purpose: str = "assistant",
        origin_id: str | None = None,
    ) -> dict[str, Any]:
        if not self.allowed(p, kind, sid, "write"):
            raise Denied("Write denied")
        if purpose not in p.purposes or classification not in LEVELS:
            raise Denied("Purpose/classification denied")
        scope = self.scope(p, kind, sid)
        if scope is None:
            raise Denied("Write denied")
        if (
            LEVELS[classification] > LEVELS.get(p.clearance, -1)
            or LEVELS[classification] < LEVELS[scope["classification"]]
        ):
            raise Denied("Classification denied")
        if not content.strip() or not source.strip():
            raise ValueError("Content/source required")
        mid = uuid.uuid4().hex
        now = utc()
        mapping = {
            "tenant": p.tenant,
            "kind": kind,
            "scope_id": sid,
            "content": content,
            "source": source,
            "memory_type": memory_type,
            "classification": classification,
            "purpose": purpose,
            "version": "1",
            "status": "active",
            "created_by": p.subject,
            "created_at": now,
            "origin_id": origin_id or "",
        }
        pipe = self.client.pipeline(True)
        pipe.hset(self._mem_key(p.tenant, mid), mapping=mapping)
        pipe.zadd(self._memidx_key(p.tenant, kind, sid), {mid: _created_at_ms(now)})
        pipe.hset(
            self._rev_key(p.tenant, mid, 1),
            mapping={
                "content": content,
                "status": "active",
                "actor": p.subject,
                "at": now,
            },
        )
        pipe.execute()
        self.log(p, "write", mid)
        return self.get(p, mid, purpose)

    def get(
        self, p: Principal, mid: str, purpose: str = "assistant"
    ) -> dict[str, Any]:
        data = self.client.hgetall(self._mem_key(p.tenant, mid))
        if not data or data.get("status") != "active":
            raise KeyError(mid)
        row = self._mem_from_hash(mid, data)
        if (
            purpose not in p.purposes
            or row["purpose"] != purpose
            or LEVELS.get(p.clearance, -1) < LEVELS[row["classification"]]
            or not self.allowed(p, row["kind"], row["scope_id"], "read")
        ):
            raise Denied("Read denied")
        return row

    def search(
        self,
        p: Principal,
        query: str,
        scopes: list[tuple[str, str]],
        purpose: str = "assistant",
        limit: int = 20,
        max_chars: int = 6000,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        if purpose not in p.purposes or not 1 <= limit <= 100 or not 1 <= max_chars <= 100000:
            raise Denied("Invalid query")
        words = [w.casefold() for w in query.split() if w]
        if not words:
            return {"context": "", "items": [], "manifest": []}
        rows: list[dict[str, Any]] = []
        for kind, sid in set(tuple(s) for s in scopes):
            if not self.allowed(p, kind, sid, "read"):
                continue
            ids = self.client.zrevrange(self._memidx_key(p.tenant, kind, sid), 0, -1) or []
            for mid in ids:
                data = self.client.hgetall(self._mem_key(p.tenant, mid))
                if not data or data.get("status") != "active":
                    continue
                if data.get("purpose") != purpose:
                    continue
                if LEVELS.get(p.clearance, -1) < LEVELS.get(data.get("classification", "internal"), 99):
                    continue
                content = data.get("content", "")
                if not any(w in content.casefold() for w in words):
                    continue
                rows.append(self._mem_from_hash(mid, data))
        rows.sort(
            key=lambda r: (
                sum(r["content"].casefold().count(w) for w in words),
                r["created_at"],
            ),
            reverse=True,
        )
        items: list[dict[str, Any]] = []
        budget = max_chars
        for r in rows:
            if len(items) >= limit:
                break
            if len(r["content"]) <= budget:
                items.append(r)
                budget -= len(r["content"])
        return {
            "context": "\n\n".join(r["content"] for r in items),
            "items": items,
            "manifest": [
                {
                    "id": r["id"],
                    "source": r["source"],
                    "version": r["version"],
                    "scope": r["kind"] + "/" + r["scope_id"],
                }
                for r in items
            ],
        }

    def revise(
        self,
        p: Principal,
        mid: str,
        content: str,
        expected_version: int,
        delete: bool = False,
    ) -> dict[str, Any] | None:
        r = self.get(p, mid)
        if not self.allowed(p, r["kind"], r["scope_id"], "write"):
            raise Denied("Update denied")
        if not delete and not content.strip():
            raise ValueError("Empty content")
        mkey = self._mem_key(p.tenant, mid)
        watch_error = getattr(self._redis_mod, "WatchError", Exception)
        new_content = "" if delete else content
        new_status = "deleted" if delete else "active"
        new_version = int(expected_version) + 1
        now = utc()
        for _ in range(16):
            try:
                with self.client.pipeline(True) as pipe:
                    pipe.watch(mkey)
                    cur = pipe.hget(mkey, "version")
                    status = pipe.hget(mkey, "status")
                    if cur is None or status != "active" or int(cur) != int(expected_version):
                        pipe.unwatch()
                        raise Conflict("Version conflict")
                    pipe.multi()
                    pipe.hset(
                        mkey,
                        mapping={
                            "content": new_content,
                            "version": str(new_version),
                            "status": new_status,
                        },
                    )
                    pipe.hset(
                        self._rev_key(p.tenant, mid, new_version),
                        mapping={
                            "content": new_content,
                            "status": new_status,
                            "actor": p.subject,
                            "at": now,
                        },
                    )
                    if delete:
                        pipe.zrem(
                            self._memidx_key(p.tenant, r["kind"], r["scope_id"]), mid
                        )
                    pipe.execute()
                break
            except watch_error:
                continue
        else:
            raise Conflict("Version conflict")
        self.log(p, "delete" if delete else "revise", mid)
        return None if delete else self.get(p, mid)

    def promote(
        self,
        p: Principal,
        mid: str,
        target_kind: str,
        target_id: str,
        purpose: str = "assistant",
    ) -> dict[str, Any]:
        source = self.get(p, mid, purpose)
        if not self.allowed(p, target_kind, target_id, "write"):
            raise Denied("Promotion denied")
        return self.write(
            p,
            target_kind,
            target_id,
            source["content"],
            "promotion:" + mid,
            source["memory_type"],
            source["classification"],
            purpose,
            mid,
        )
