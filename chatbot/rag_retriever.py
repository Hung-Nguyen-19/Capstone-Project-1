"""Re-export the Phase 2C RAG index and add live snapshot context retrieval."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from dashboard.rag_engine import CatalogRAGIndex, get_rag_index, normalize_text, tokenize

ROOT = Path(__file__).resolve().parents[1]

__all__ = [
    "CatalogRAGIndex",
    "get_rag_index",
    "normalize_text",
    "tokenize",
    "retrieve_context_bundle",
]


def retrieve_context_bundle(
    query: str,
    dashboard_data: dict[str, Any],
    *,
    device_name: str | None = None,
    rule_ids: list[str] | None = None,
    fields: list[str] | None = None,
    top_k: int = 5,
    root: Path = ROOT,
) -> dict[str, Any]:
    """Retrieve relevant 2,000-rule RAG entries and pair them with live snapshot evidence."""
    index = get_rag_index(root)
    hits = index.search(
        query,
        device=device_name,
        rule_ids=rule_ids,
        fields=fields,
        top_k=top_k,
    )
    findings_doc = dashboard_data.get("findings") or {}
    incidents_doc = dashboard_data.get("incidents") or {}
    return {
        "query": query,
        "target_device": device_name,
        "catalog_total": index.total_rules,
        "runtime_families_total": index.total_runtime_families,
        "rag_hits": hits,
        "health": dashboard_data.get("health") or {},
        "pipeline": dashboard_data.get("pipeline") or {},
        "active_findings_count": len(findings_doc.get("findings") or []),
        "needs_review_count": len(findings_doc.get("needs_review") or []),
        "open_incidents_count": sum(
            1
            for inc in (incidents_doc.get("incidents") or [])
            if isinstance(inc, dict) and str(inc.get("state") or "").upper() in ("NEW", "ONGOING")
        ),
    }
