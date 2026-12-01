"""Unit tests for Phase 2C: chatbot/ package (RAG 5000 + LLM + ChatGPT Plus Bridge)."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from chatbot.chatbot_service import (
    ask_chatbot,
    get_chatbot_status,
    search_rag_catalog,
    update_llm_config,
)


class TestChatbotPhase2C(unittest.TestCase):
    def test_status_reports_5000_rules_and_47_families(self) -> None:
        status = get_chatbot_status(ROOT)
        self.assertEqual(status["catalog_rules"], 5000)
        self.assertEqual(status["runtime_families"], 47)
        self.assertIn("INV", status["categories"])
        self.assertIn("OSPF", status["categories"])

    def test_search_rag_catalog_with_category_and_device(self) -> None:
        hits = search_rag_catalog("BO1", device="BO1", category="INV", top_k=5, root=ROOT)
        self.assertGreaterEqual(len(hits), 1)
        for hit in hits:
            self.assertEqual(hit["category"], "INV")

    def test_chat_can_be_explicitly_disabled(self) -> None:
        res = ask_chatbot("Trạng thái R1?", use_llm=False, root=ROOT)
        self.assertEqual(res["mode"], "llm_disabled")
    def test_save_and_load_llm_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            cfg = update_llm_config(
                {
                    "provider": "openai",
                    "model": "gpt-6.2-sol",
                    "api_key": "sk-proj-1234567890abcdef",
                    "base_url": "https://api.openai.com/v1",
                },
                root=tmp_root,
            )
            self.assertTrue(cfg["enabled"])
            self.assertEqual(cfg["provider"], "openai")
            self.assertEqual(cfg["model"], "gpt-6.2-sol")
            self.assertTrue(cfg["has_api_key"])
            self.assertEqual(cfg["masked_key"], "configured")
            self.assertNotIn("api_key", cfg)


if __name__ == "__main__":
    unittest.main()


