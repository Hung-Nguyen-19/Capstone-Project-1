"""Small read-only HTTP API and static-file server for the rebuilt frontend."""
from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from chatbot.chatbot_service import (
    ask_chatbot,
    get_chatbot_status,
    search_rag_catalog,
    update_llm_config,
)
from .data_access import load_dashboard
from monitoring.live_monitor import LiveMonitor
from .llm_client import get_llm_config
from .rag_engine import get_rag_index


PROJECT_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIST = PROJECT_ROOT / "frontend" / "dist"


def jsonable(value: Any) -> Any:
    """Convert the existing read-only snapshot into a JSON-safe value."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(item) for item in value]
    return value


def snapshot_payload() -> dict[str, Any]:
    data = load_dashboard(PROJECT_ROOT)
    status = get_chatbot_status(PROJECT_ROOT)
    llm_cfg = status["llm"]
    data["rag_status"] = {
        "catalog_rules_loaded": status["catalog_rules"],
        "runtime_families_loaded": status["runtime_families"],
        "categories": status["categories"],
        "llm_provider": llm_cfg.get("provider", "offline_rag"),
        "llm_model": llm_cfg.get("model", "catalog_2000_rag_bm25"),
        "llm_enabled": bool(llm_cfg.get("enabled")),
        "has_api_key": bool(llm_cfg.get("has_api_key")),
        "masked_key": llm_cfg.get("masked_key", ""),
    }
    data['llm_providers'] = status['providers']
    return jsonable(data)


class AppHandler(SimpleHTTPRequestHandler):
    """Serve API routes and the built single-page application."""

    server_version = "NetTopoAI/2.2-RAG-LLM"

    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".js": "application/javascript",
        ".mjs": "application/javascript",
        ".css": "text/css",
        ".svg": "image/svg+xml",
        ".json": "application/json",
        ".wasm": "application/wasm",
    }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, directory=str(FRONTEND_DIST), **kwargs)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Suppress routine browser polling noise (for example /api/live every
        # second). Operational status/configuration cycles are logged by the
        # live monitor instead.
        return

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length else b"{}"
            value = json.loads(raw.decode("utf-8"))
            return value if isinstance(value, dict) else {}
        except (ValueError, UnicodeError, json.JSONDecodeError):
            return {}

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/api/live":
            monitor = getattr(self.server, 'live_monitor', None)
            data = monitor.payload() if monitor else {'monitor': {'enabled': False, 'state': 'disabled'}, 'devices': [], 'live_events': []}
            requested_revision = (parse_qs(parsed.query).get('revision') or [''])[0]
            if requested_revision == str(data['monitor'].get('config_revision', 'none')):
                fields = {'uid', 'id', 'name', 'type', 'interfaces', 'status', 'power_status', 'reachability',
                          'status_reason', 'config_status', 'config_error', 'config_updated_at', 'new_device',
                          'live_last_checked', 'gateway_probe'}
                data['devices'] = [{k: v for k, v in d.items() if k in fields} for d in data['devices']]
                data.pop('live_findings', None)
                data['partial'] = True
            self._send_json(data)
            return
        if path == "/api/notifications/status":
            monitor = getattr(self.server, 'live_monitor', None)
            self._send_json(monitor.notifier.status() if monitor else {'enabled': False, 'configured': False})
            return
        if path == "/api/health":
            rag_index = get_rag_index(PROJECT_ROOT)
            llm_cfg = get_llm_config(PROJECT_ROOT)
            self._send_json({
                "status": "ok",
                "service": "nettopoai-api",
                "rag_rules": rag_index.total_rules,
                "runtime_families": rag_index.total_runtime_families,
                "llm_provider": llm_cfg.get("provider"),
                "llm_enabled": bool(llm_cfg.get("enabled")),
            })
            return
        if path in ("/api/rag/status", "/api/llm/config"):
            self._send_json(get_chatbot_status(PROJECT_ROOT))
            return
        if path == "/api/rag/search":
            params = parse_qs(parsed.query)
            query = (params.get("q") or params.get("query") or [""])[0]
            device = (params.get("device") or [None])[0]
            category = (params.get("category") or [None])[0]
            top_k = min(max(int((params.get("top_k") or ["8"])[0]), 1), 30)
            hits = search_rag_catalog(query, device=device, category=category, top_k=top_k, root=PROJECT_ROOT)
            self._send_json({
                "query": query,
                "device": device,
                "category": category,
                "count": len(hits),
                "results": hits,
            })
            return
        if path == "/api/llm/chatgpt-plus-bundle":
            self._send_json({"error": "Use /api/chat with OpenAI GPT-6.2 Sol"}, 410)
            return
        if path == "/api/snapshot":
            try:
                self._send_json(snapshot_payload())
            except Exception as exc:
                self._send_json({"error": f"Snapshot could not be loaded: {type(exc).__name__}: {exc}"}, 500)
            return
        if path.startswith("/api/"):
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            return

        # Vite's history fallback: all client routes resolve to the SPA shell.
        requested = FRONTEND_DIST / path.lstrip("/")
        if path != "/" and requested.is_file():
            super().do_GET()
            return
        index = FRONTEND_DIST / "index.html"
        if not index.is_file():
            self._send_json(
                {"error": "Frontend build is missing. Run: cd frontend && npm install && npm run build"},
                HTTPStatus.SERVICE_UNAVAILABLE,
            )
            return
        body = index.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        # Revalidate the shell so a reload always picks up the current hashed bundle.
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/devices/refresh-config":
            # Only this same-origin UI may enqueue read-only collection work.
            origin = self.headers.get('Origin')
            if origin and urlparse(origin).netloc != self.headers.get('Host'):
                self._send_json({'error': 'Origin not allowed'}, 403)
                return
            monitor = getattr(self.server, 'live_monitor', None)
            if monitor is None or not monitor.settings['enabled']:
                self._send_json({'error': 'Giám sát trực tiếp chưa được bật'}, 503)
                return
            payload = self._read_json()
            try:
                self._send_json(monitor.request_config(str(payload.get('uid') or '')), 202)
            except KeyError:
                self._send_json({'error': 'Thiết bị chưa được phát hiện hoặc đã bị xóa'}, 404)
            return
        if path == "/api/llm/config":
            payload = self._read_json()
            try:
                cfg = update_llm_config(payload, root=PROJECT_ROOT)
                self._send_json({"status": "ok", "llm": cfg})
            except Exception as exc:
                self._send_json({"error": f"Could not save LLM settings: {type(exc).__name__}: {exc}"}, 500)
            return
        if path == "/api/chat":
            payload = self._read_json()
            provider = payload.get('provider', 'openai')
            if provider not in ('openai', 'qwen'):
                self._send_json({'error': 'provider must be openai or qwen'}, 400)
                return
            prompt = str(payload.get("prompt") or "")
            use_llm = payload.get("use_llm")
            history = payload.get("history")
            try:
                result = ask_chatbot(
                    prompt,
                    live=monitor.payload() if (monitor := getattr(self.server, 'live_monitor', None)) else None,
                    history=history if isinstance(history, list) else None,
                    use_llm=use_llm if isinstance(use_llm, bool) else None,
                    root=PROJECT_ROOT,
                    provider=provider,
                )
                safe_llm = {k: v for k, v in (result.get("llm") or {}).items() if k != "api_key"}
                self._send_json({
                    "answer": result.get("answer", ""),
                    "mode": result.get("mode", "llm_error"),
                    "rag_hits": result.get("rag_hits", []),
                    "llm": safe_llm,
                    "sources": result.get("sources", {}),
                })
            except Exception as exc:
                logging.getLogger("toponetai.chat").exception("Chat request failed")
                self._send_json({"error": f"Assistant could not answer: {type(exc).__name__}: {exc}"}, 500)
            return
        self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)


def serve(host: str = "127.0.0.1", port: int = 8501) -> None:
    if not FRONTEND_DIST.exists():
        print("[nettopoai] frontend/dist is missing; build the frontend before launching.")
    rag_index = get_rag_index(PROJECT_ROOT)
    llm_cfg = get_llm_config(PROJECT_ROOT)
    print(
        f"[nettopoai] Loaded RAG Catalog: {rag_index.total_rules} rules + "
        f"{rag_index.total_runtime_families} runtime families | LLM mode: {llm_cfg.get('provider')} ({llm_cfg.get('model')})"
    )
    server = ThreadingHTTPServer((host, port), AppHandler)
    monitor = LiveMonitor(PROJECT_ROOT)
    server.live_monitor = monitor
    try:
        monitor.start()
    except (Exception, SystemExit) as exc:
        monitor.settings['enabled'] = False
        print(f"[nettopoai] Live monitor unavailable: {type(exc).__name__}. Install requirements-live.txt and check monitoring/live_settings.json")
    print(f"[nettopoai] NetTopoAI is running at http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[nettopoai] Shutting down")
    finally:
        monitor.stop()
        server.server_close()


if __name__ == "__main__":
    serve(
        host=os.environ.get("NETTOPOAI_HOST", "127.0.0.1"),
        port=int(os.environ.get("NETTOPOAI_PORT", "8501")),
    )
