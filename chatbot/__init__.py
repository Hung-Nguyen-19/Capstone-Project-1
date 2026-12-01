"""NetTopoAI Phase 2C — Grounded RAG + LLM (OpenAI GPT / Multi-LLM) + Chatbot package."""
from __future__ import annotations

from .chatbot_service import (
    ask_chatbot,
    get_chatbot_status,
    search_rag_catalog,
    update_llm_config,
)

__all__ = [
    "ask_chatbot",
    "get_chatbot_status",
    "search_rag_catalog",
    "update_llm_config",
]
