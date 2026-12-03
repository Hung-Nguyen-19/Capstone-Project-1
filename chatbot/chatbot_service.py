"""NetTopoAI Phase 2C — Complete RAG + LLM + Chatbot Orchestrator."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .realtime_chat import answer_live
from dashboard.llm_client import get_llm_config, save_llm_settings
from dashboard.rag_engine import get_rag_index

ROOT = Path(__file__).resolve().parents[1]


def ask_chatbot(
    prompt: str,
    *,
    data: dict[str, Any] | None = None,
    live: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
    use_llm: bool | None = None,
    root: Path = ROOT,
    provider: str = 'openai',
) -> dict[str, Any]:
    """Read fresh evidence each turn; legacy dashboard data is ignored."""
    if provider not in ('openai', 'qwen'):
        raise ValueError('provider must be openai or qwen')
    return answer_live(prompt, root=root, live=live, history=history, use_llm=use_llm, provider=provider)


def search_rag_catalog(
    query: str,
    *,
    device: str | None = None,
    category: str | None = None,
    top_k: int = 8,
    root: Path = ROOT,
) -> list[dict[str, Any]]:
    """Search the 5,000-entry RAG catalog with optional device and category filters."""
    index = get_rag_index(root)
    cat_upper = str(category or "").strip().upper()
    if not query.strip():
        # Return browseable slice if query is empty
        records = index.records
        if cat_upper and cat_upper != "ALL":
            records = [r for r in records if r["category"] == cat_upper]
        if device:
            dev_norm = device.lower().replace(" ", "_")
            records = [r for r in records if dev_norm in r["devices_norm"]]
        return [
            {
                "rule_id": r["rule_id"],
                "runtime_adapter": r["runtime_adapter"],
                "category": r["category"],
                "category_name": r["category_name"],
                "title": r["title"],
                "devices": r["devices"],
                "readiness": r["readiness"],
                "scope": r["scope"],
                "diagnostic_commands": r["diagnostic_commands"],
                "possible_causes": r["possible_causes"],
                "recommended_actions": r["recommended_actions"],
                "text": r["text"],
                "score": 1.0,
            }
            for r in records[:top_k]
        ]

    hits = index.search(query, device=device, top_k=max(top_k * 3, 20))
    if cat_upper and cat_upper != "ALL":
        hits = [h for h in hits if str(h.get("category") or "").upper() == cat_upper]
    return hits[:top_k]


def get_chatbot_status(root: Path = ROOT) -> dict[str, Any]:
    """Return RAG index counts, runtime family counts, and safe LLM config."""
    index = get_rag_index(root)
    llm = get_llm_config(root)
    safe_llm = {k: v for k, v in llm.items() if k != "api_key"}
    categories = sorted({r["category"] for r in index.records if r.get("category")})
    return {
        "catalog_rules": index.total_rules,
        "runtime_families": index.total_runtime_families,
        "categories": categories,
        "llm": safe_llm,
        "providers": {name: {k: v for k, v in get_llm_config(root, name).items() if k != 'api_key'}
                      for name in ('openai', 'qwen')},
    }


def update_llm_config(payload: dict[str, Any], root: Path = ROOT) -> dict[str, Any]:
    """Save LLM settings (OpenAI / ChatGPT Plus / Gemini / Ollama) and return safe config."""
    cfg = save_llm_settings(payload, root)
    return {k: v for k, v in cfg.items() if k != "api_key"}



