"""Smoke tests for the HTTP API server, RAG endpoints, and static SPA bundle."""
from __future__ import annotations

import io
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dashboard.api_server import AppHandler, FRONTEND_DIST


class _MockSocket:
    def __init__(self, req_bytes: bytes) -> None:
        self._rfile = io.BytesIO(req_bytes)
        self._wfile = io.BytesIO()

    def makefile(self, mode: str, *args, **kwargs):
        return self._rfile if "r" in mode else self._wfile

    def sendall(self, data: bytes) -> None:
        self._wfile.write(data)


class _DummyServer:
    server_name = "127.0.0.1"
    server_port = 8501


def _dispatch(method: str, path: str, body: dict | None = None) -> tuple[int, dict[str, str], bytes]:
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    lines = [
        f"{method} {path} HTTP/1.1",
        "Host: 127.0.0.1:8501",
    ]
    if raw_body:
        lines.append("Content-Type: application/json")
        lines.append(f"Content-Length: {len(raw_body)}")
    raw_req = ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8") + raw_body
    sock = _MockSocket(raw_req)
    AppHandler(sock, ("127.0.0.1", 55000), _DummyServer())
    raw_resp = sock._wfile.getvalue()
    head_bytes, _, payload = raw_resp.partition(b"\r\n\r\n")
    head_lines = head_bytes.decode("iso-8859-1").split("\r\n")
    status_code = int(head_lines[0].split(" ")[1])
    headers = {}
    for hline in head_lines[1:]:
        if ":" in hline:
            k, v = hline.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status_code, headers, payload


class ApiServerSmokeTests(unittest.TestCase):
    def _get_json(self, path: str) -> dict:
        status, _, body = _dispatch("GET", path)
        self.assertEqual(status, 200)
        return json.loads(body.decode("utf-8"))

    def _post_json(self, path: str, payload: dict) -> dict:
        status, _, body = _dispatch("POST", path, payload)
        self.assertEqual(status, 200)
        return json.loads(body.decode("utf-8"))

    def test_health_and_rag_status(self) -> None:
        health = self._get_json("/api/health")
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["rag_rules"], 5000)
        self.assertEqual(health["runtime_families"], 47)

        rag_status = self._get_json("/api/rag/status")
        self.assertEqual(rag_status["catalog_rules"], 5000)
        self.assertEqual(rag_status["runtime_families"], 47)

    def test_rag_search_endpoint(self) -> None:
        res = self._get_json("/api/rag/search?q=NTA-INV-005&top_k=3")
        self.assertGreaterEqual(res["count"], 1)
        self.assertEqual(res["results"][0]["rule_id"], "NTA-INV-005")

    def test_snapshot_endpoint(self) -> None:
        snap = self._get_json("/api/snapshot")
        self.assertIn("devices", snap)
        self.assertIn("findings", snap)
        self.assertIn("rag_status", snap)
        self.assertEqual(snap["rag_status"]["catalog_rules_loaded"], 5000)

    def test_chat_endpoint_can_disable_llm(self) -> None:
        chat = self._post_json("/api/chat", {"prompt": "Trạng thái R1?", "use_llm": False})
        self.assertEqual(chat["mode"], "llm_disabled")
        self.assertIn("sources", chat)
        self.assertEqual(chat["rag_hits"], [])

    def test_old_chatgpt_bridge_is_retired(self) -> None:
        status, _, body = _dispatch("GET", "/api/llm/chatgpt-plus-bundle?q=VPC_IT")
        self.assertEqual(status, 410)
        self.assertIn("GPT-6.2 Sol", json.loads(body)["error"])
    def test_spa_index_served(self) -> None:
        self.assertTrue((FRONTEND_DIST / "index.html").is_file())
        status, headers, body = _dispatch("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("content-type", ""))
        self.assertEqual(headers.get("cache-control"), "no-cache")
        self.assertIn('<div id="root"></div>', body.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()


