"""Redis working-memory backend (fakeredis when available)."""
from __future__ import annotations

import time

import pytest

from caas.working import WorkingMemory, WorkingSnapshot, Turn

fakeredis = pytest.importorskip("fakeredis")
redis = pytest.importorskip("redis")

from caas.redis_backend import RedisWorkingBackend, snapshot_from_json, snapshot_to_json


def test_snapshot_roundtrip():
    snap = WorkingSnapshot(
        "t",
        "a",
        "s",
        2,
        [Turn("1", "user", "hi", 1.0, {"k": 1})],
        time.time() + 60,
    )
    back = snapshot_from_json(snapshot_to_json(snap))
    assert back.revision == 2
    assert back.turns[0].content == "hi"
    assert back.turns[0].meta == {"k": 1}


def test_redis_working_cas_with_fakeredis():
    client = fakeredis.FakeRedis(decode_responses=True)
    backend = RedisWorkingBackend(client=client)
    wm = WorkingMemory(backend=backend, ttl_sec=60, max_turns=5, max_chars=2000)

    s = wm.append("acme", "alice", "s1", "user", "hello")
    assert s.revision == 1
    s2 = wm.append("acme", "alice", "s1", "assistant", "world")
    assert s2.revision == 2
    assert [t.content for t in s2.turns] == ["hello", "world"]

    got = wm.get("acme", "alice", "s1")
    assert got.revision == 2

    # Failed CAS: stale expected revision
    stale = WorkingSnapshot(
        "acme", "alice", "s1", 99, [], time.time() + 60
    )
    assert backend.cas("acme:alice:s1", 0, stale) is False

    wm.clear("acme", "alice", "s1")
    empty = wm.get("acme", "alice", "s1")
    assert empty.revision == 0
    assert empty.turns == []
