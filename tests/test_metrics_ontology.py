"""Governed metrics + ontology planes."""
from __future__ import annotations

import pytest

from caas.context_service import ContextService
from caas.multiscope import Conflict, Denied, Memory, Principal


def _svc():
    return ContextService(Memory(":memory:"))


def test_metric_upsert_search_and_clearance():
    svc = _svc()
    p = Principal("acme", "alice", frozenset({"finance"}), clearance="internal")
    m = svc.upsert_metric(
        p,
        "arr",
        "Annual Recurring Revenue",
        "Sum of contracted recurring revenue annualized",
        "SUM(contract_value * months/12)",
        unit="USD",
        grain="month",
        dimensions=["region", "product"],
        classification="internal",
    )
    assert m["key"] == "arr"
    assert m["version"] == 1
    assert m["dimensions"] == ["region", "product"]

    hits = svc.search_metrics(p, "ARR recurring revenue")
    assert hits and hits[0]["key"] == "arr"

    # Restricted metric hidden from lower clearance
    admin = Principal("acme", "alice", frozenset({"finance"}), clearance="restricted")
    svc.upsert_metric(
        admin,
        "exec_bonus_pool",
        "Exec Bonus Pool",
        "Confidential bonus pool",
        "SUM(bonus)",
        classification="restricted",
    )
    low = Principal("acme", "bob", clearance="internal")
    assert all(h["key"] != "exec_bonus_pool" for h in svc.search_metrics(low, "bonus"))
    with pytest.raises(Denied):
        svc.get_metric(low, "exec_bonus_pool")


def test_metric_version_conflict_and_kill_switch():
    svc = _svc()
    p = Principal("acme", "alice")
    m = svc.upsert_metric(p, "nrr", "NRR", "Net revenue retention", "ending/start")
    with pytest.raises(Conflict):
        svc.revise_metric(p, m["id"], expected_version=99, name="Nope")
    revised = svc.revise_metric(p, m["id"], expected_version=1, description="Updated NRR")
    assert revised["version"] == 2

    svc.set_kill_switch(p, True, "freeze")
    with pytest.raises(Denied):
        svc.upsert_metric(p, "churn", "Churn", "d", "f")
    svc.set_kill_switch(p, False, "ok")


def test_ontology_concepts_relations_and_expand():
    svc = _svc()
    p = Principal("acme", "alice")
    arr = svc.upsert_concept(
        p,
        "arr",
        "ARR",
        "Annual Recurring Revenue",
        concept_type="metric",
        synonyms=["Annual Recurring Revenue", "recurring revenue"],
    )
    assert arr["preferred_label"] == "ARR"
    assert len(arr["terms"]) >= 2

    fin = svc.upsert_concept(
        p, "financial_metric", "Financial Metric", "A measurable financial KPI", concept_type="entity"
    )
    rel = svc.relate_concepts(p, "arr", "is_a", "financial_metric")
    assert rel["relation"] == "is_a"

    got = svc.get_concept(p, "arr")
    assert any(r["relation"] == "is_a" for r in got["relations"])

    hits = svc.search_ontology(p, "recurring revenue")
    assert hits and hits[0]["key"] == "arr"

    expanded = svc.expand_query_terms(p, "ARR")
    assert any("Recurring" in t or t == "ARR" for t in expanded)


def test_assemble_includes_metrics_and_ontology():
    svc = _svc()
    p = Principal("acme", "alice", frozenset({"platform"}))
    mem = svc.memory
    mem.create_scope(p, "personal", "alice")
    svc.upsert_metric(
        p,
        "arr",
        "Annual Recurring Revenue",
        "Canonical ARR",
        "SUM(arr)",
        unit="USD",
        grain="month",
    )
    svc.upsert_concept(
        p,
        "arr",
        "ARR",
        "Annual Recurring Revenue metric concept",
        concept_type="metric",
        synonyms=["Annual Recurring Revenue"],
    )
    pack = svc.assemble(p, "s1", "What is ARR?", [("personal", "alice")], max_chars=4000)
    planes = {s["plane"] for s in pack["sections"]}
    assert "metrics" in planes
    assert "ontology" in planes
    assert "Governed metrics" in pack["prompt"]
    assert any(m["scope"].startswith("metrics/") for m in pack["manifest"])
    assert any(m["scope"].startswith("ontology/") for m in pack["manifest"])
