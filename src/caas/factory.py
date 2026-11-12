"""Backend selection: SQLite, PostgreSQL+pgvector, or Redis-native memory.

Optional ``CAAS_REDIS_URL`` also backs hot working memory and the knowledge
search index when the durable SoR is SQLite/Postgres. When the durable SoR is
Redis (``CAAS_DATABASE_URL=redis://…``), the same Redis backs durable scopes,
context planes, working memory, and (with Redis Stack) RediSearch.

See docs/REDIS.md.
"""
from __future__ import annotations

import os
from typing import Any

from .multiscope import Memory
from .postgres import database_url


def open_memory(url: str | None = None, **kwargs: Any):
    """Return Memory, PostgresMemory, or RedisMemory based on URL / env."""
    dsn = url if url is not None else database_url()
    if dsn.startswith("postgres"):
        from .pgmemory import PostgresMemory

        return PostgresMemory(dsn, **kwargs)
    if dsn.startswith("redis"):
        from .redis_memory import RedisMemory

        return RedisMemory(dsn, **kwargs)
    # Treat empty / missing as in-memory SQLite; file paths stay SQLite.
    path = dsn or os.getenv("CAAS_SCOPED_DB", ":memory:")
    return Memory(path)


def redis_configured() -> bool:
    dsn = database_url()
    return bool(os.getenv("CAAS_REDIS_URL") or dsn.startswith("redis"))
