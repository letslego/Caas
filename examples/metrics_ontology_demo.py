"""Demo governed metrics catalog + ontology vocabulary in assemble()."""
from __future__ import annotations

from caas.context_service import ContextService
from caas.multiscope import Memory, Principal


def main() -> None:
    svc = ContextService(Memory(":memory:"))
    p = Principal("acme", "alice", frozenset({"finance", "platform"}))
    svc.memory.create_scope(p, "personal", "alice")

    svc.upsert_metric(
        p,
        "arr",
        "Annual Recurring Revenue",
        "Sum of contracted recurring revenue, annualized",
        "SUM(contract_mrr * 12)",
        unit="USD",
        grain="month",
        dimensions=["region", "product"],
    )
    svc.upsert_concept(
        p,
        "arr",
        "ARR",
        "Annual Recurring Revenue",
        concept_type="metric",
        synonyms=["Annual Recurring Revenue", "recurring revenue"],
    )
    svc.upsert_concept(
        p,
        "financial_metric",
        "Financial Metric",
        "A measurable financial KPI",
        concept_type="entity",
    )
    svc.relate_concepts(p, "arr", "is_a", "financial_metric")

    print("metrics:", svc.search_metrics(p, "ARR"))
    print("ontology:", svc.search_ontology(p, "recurring"))
    pack = svc.assemble(p, "s1", "Explain ARR", [("personal", "alice")])
    print("\n--- assemble prompt ---\n")
    print(pack["prompt"])
    print("\nplanes:", [s["plane"] for s in pack["sections"]])


if __name__ == "__main__":
    main()
