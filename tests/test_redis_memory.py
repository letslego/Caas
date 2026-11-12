"""Redis-native durable memory + context planes (fakeredis)."""
from __future__ import annotations

import pytest

fakeredis = pytest.importorskip("fakeredis")
pytest.importorskip("redis")

from caas.context_service import ContextService
from caas.factory import open_memory
from caas.multiscope import Conflict, Denied, Principal
from caas.redis_memory import RedisMemory


@pytest.fixture
def mem():
    client = fakeredis.FakeRedis(decode_responses=True)
    return RedisMemory(client=client)


def test_factory_selects_redis():
    client = fakeredis.FakeRedis(decode_responses=True)
    m = open_memory("redis://unit-test/0", client=client)
    assert isinstance(m, RedisMemory)


def test_isolation_and_promotion(mem: RedisMemory):
    a = Principal("t", "alice", frozenset({"eng"}))
    b = Principal("t", "bob", frozenset({"eng"}))
    other = Principal("other", "alice")
    mem.create_scope(a, "personal", "alice")
    mem.create_scope(a, "team", "eng")
    original = mem.write(a, "personal", "alice", "Apollo decision", "chat")
    assert mem.search(b, "Apollo", [("personal", "alice")])["items"] == []
    assert mem.search(other, "Apollo", [("personal", "alice")])["items"] == []
    mem.grant(a, "team", "eng", "group:eng", "read")
    promoted = mem.promote(a, original["id"], "team", "eng")
    assert promoted["id"] != original["id"]
    assert len(mem.search(b, "Apollo", [("team", "eng")])["items"]) == 1
    with pytest.raises(Denied):
        mem.write(b, "team", "eng", "oops", "chat")
    mem.revoke(a, "team", "eng", "group:eng", "read")
    assert mem.search(b, "Apollo", [("team", "eng")])["items"] == []


def test_revision_cas(mem: RedisMemory):
    a = Principal("t", "a")
    mem.create_scope(a, "personal", "a")
    r = mem.write(a, "personal", "a", "old", "chat")
    assert mem.revise(a, r["id"], "new", 1)["version"] == 2
    with pytest.raises(Conflict):
        mem.revise(a, r["id"], "stale", 1)
    mem.revise(a, r["id"], "", 2, delete=True)
    assert mem.search(a, "new", [("personal", "a")])["items"] == []


def test_context_service_planes_redis(mem: RedisMemory):
    svc = ContextService(mem)
    p = Principal("acme", "alice", frozenset({"platform"}))
    mem.create_scope(p, "personal", "alice")
    mem.write(p, "personal", "alice", "Orion uses Redis memory", "chat")

    svc.set_profile_fact(p, "verbosity", "concise")
    assert svc.get_profile(p)["facts"]["verbosity"]["value"] == "concise"

    svc.append_turn(p, "sess-1", "user", "What store did we pick?")
    svc.record_episode(p, "decision", "Chose Redis", "For hot+warm native planes")
    doc = svc.ingest_document(
        p,
        "Runbook",
        "Orion context layer can run fully on Redis with HASH scopes and RediSearch.",
        "wiki",
    )
    assert doc["chunks"] >= 1

    pack = svc.assemble(
        p,
        "sess-1",
        "Redis Orion",
        [("personal", "alice")],
        max_chars=4000,
        include_operational=True,
    )
    assert pack["timings_ms"]["total_ms"] >= 0
    planes = {s["plane"] for s in pack["sections"]}
    assert planes & {"durable", "knowledge", "profile", "working", "episodic"}

    svc.set_caps(p, max_steps=2)
    svc.record_usage(p, steps=1)
    with pytest.raises(Denied):
        svc.record_usage(p, steps=5)

    svc.set_kill_switch(p, True, "maintenance")
    with pytest.raises(Denied):
        svc.append_turn(p, "sess-1", "user", "blocked")
    svc.set_kill_switch(p, False, "ok")


def test_tenant_wall_on_keys(mem: RedisMemory):
    a = Principal("acme", "alice")
    b = Principal("beta", "alice")
    mem.create_scope(a, "personal", "alice")
    mem.write(a, "personal", "alice", "secret-acme", "chat")
    mem.create_scope(b, "personal", "alice")
    assert mem.search(b, "secret-acme", [("personal", "alice")])["items"] == []
