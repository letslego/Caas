"""Demo: full context/memory layer native to Redis.

Requires Redis (or set nothing and this still runs against fakeredis if installed)::

    docker compose up -d redis
    export CAAS_DATABASE_URL=redis://127.0.0.1:6379/0
    pip install -e '.[redis]'
    python examples/redis_memory_demo.py
"""
from __future__ import annotations

import os

from caas.context_service import ContextService
from caas.factory import open_memory
from caas.multiscope import Principal


def _memory():
    url = os.getenv("CAAS_DATABASE_URL", "redis://127.0.0.1:6379/0")
    if not url.startswith("redis"):
        url = "redis://127.0.0.1:6379/0"
    try:
        mem = open_memory(url)
        mem.client.ping()
        return mem
    except Exception:
        import fakeredis

        from caas.redis_memory import RedisMemory

        print("Redis unreachable — using fakeredis for demo")
        return RedisMemory(client=fakeredis.FakeRedis(decode_responses=True))


def main() -> None:
    mem = _memory()
    svc = ContextService(mem)
    p = Principal("acme", "alice", frozenset({"platform"}))

    mem.create_scope(p, "personal", "alice")
    mem.write(p, "personal", "alice", "Orion durable memory can run on Redis HASH scopes.", "chat")
    svc.set_profile_fact(p, "verbosity", "concise")
    svc.append_turn(p, "demo", "user", "Where do we store context?")
    svc.record_episode(p, "decision", "Redis-native planes", "working+profile+durable+ops")
    svc.ingest_document(
        p,
        "Redis planes",
        "Working CAS, profile facts, durable scopes, episodes, knowledge meta, and caps all live under caas:m:{tenant}:*.",
        "wiki",
    )

    pack = svc.assemble(
        p,
        "demo",
        "Redis durable memory",
        [("personal", "alice")],
        max_chars=3000,
        include_operational=True,
    )
    print("planes:", sorted({s["plane"] for s in pack["sections"]}))
    print("prompt excerpt:\n", pack["prompt"][:500], "…")
    print("backend:", type(mem).__name__)


if __name__ == "__main__":
    main()
