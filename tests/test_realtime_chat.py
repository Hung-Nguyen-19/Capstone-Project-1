"""Regression checks for the live evidence, RAG, and OpenAI chat path."""
import io
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
import sys
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from chatbot.chatbot_service import ask_chatbot
from chatbot.realtime_chat import build_live_context, build_answer_context, compact_qwen_context
from dashboard.llm_client import get_llm_config, save_llm_settings, call_llm, MODEL, BASE_URL


class LiveChatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root/"json").mkdir()
        self.now = datetime.now(timezone.utc)
        self.write_config("10.0.0.1")
        (self.root/".env").write_text("OPENAI_API_KEY=test-secret\nNETTOPOAI_LLM_TIMEOUT=180\nCUSTOM_SETTING=keep\n")
        self.live = {"monitor": {"enabled": True, "initialized": True, "state": "live",
                     "last_update": self.now.isoformat(), "stale_after": 60,
                     "status_interval": 30, "full_config_interval": 180},
                     "devices": [{"name": "R1", "status": "down", "power_status": "down",
                                  "live_last_checked": self.now.isoformat(),
                                  "config_updated_at": (self.now-timedelta(hours=1)).isoformat(),
                                  "interfaces": [{"name": "e0", "status": "down"}]}],
                     "live_findings": [{"secret_marker": "DO_NOT_USE_FINDINGS"}],
                     "live_events": [{"message": "DO_NOT_USE_EVENTS"}]}
    def write_config(self, ip):
        (self.root/"json/Auto_Collect.json").write_text(json.dumps({
            "metadata": {"collected_at_utc": self.now.isoformat()},
            "nodes": [{"name": "R1", "status": "up", "ip": ip}],
            "network_segments": [{"reference": "DO_NOT_USE_PLAN"}]}))

    def test_sources_are_current_and_no_report_files_read(self):
        from chatbot import realtime_chat
        real_loader = realtime_chat.load_json
        reads = []
        def load(path):
            reads.append(Path(path).name)
            return real_loader(path)
        with patch.object(realtime_chat, "load_json", side_effect=load):
            first = build_live_context(self.root, self.live, now=self.now)
            self.write_config("10.0.0.2")
            second = build_live_context(self.root, self.live, now=self.now)
        self.assertEqual(reads, ["Auto_Collect.json", "Auto_Collect.json"])
        self.assertEqual(first["configuration"]["nodes"][0]["ip"], "10.0.0.1")
        self.assertEqual(second["configuration"]["nodes"][0]["ip"], "10.0.0.2")
        self.assertNotIn("DO_NOT_USE", json.dumps(second))
        self.assertEqual(second["eve_observations"]["devices"][0]["status"], "down")
        self.assertEqual(second["eve_observations"]["devices"][0]["config_freshness"]["state"], "STALE")

    def test_dead_eve_never_stays_up(self):
        self.live["devices"][0]["status"] = "up"
        context = build_live_context(self.root, self.live, now=self.now+timedelta(minutes=5))
        self.assertFalse(context["eve_observations"]["available"])
        row = context["eve_observations"]["devices"][0]
        self.assertEqual(row["status"], "unknown")
        self.assertEqual(row["interfaces"][0]["status"], "unknown")

    def test_qwen_context_keeps_eve_status_and_bounded_rag(self):
        context = build_live_context(self.root, self.live, now=self.now)
        context['configuration']['nodes'][0]['huge_config'] = 'x' * 50000
        context['rag_knowledge'] = {'matches': [
            {'rule_id': 'NET-IF-001', 'title': 'Cổng mạng', 'category': 'IFX',
             'runtime_adapter': 'NET-IF-001', 'text': 'Kiểm tra cổng. ' * 200}]}
        status = json.loads(compact_qwen_context(context, 'R1 đang DOWN?'))
        self.assertLessEqual(len(compact_qwen_context(context, 'R1 đang DOWN?')), 5000)
        self.assertEqual(status['eve_observations']['devices'][0]['status'], 'down')
        self.assertNotIn('huge_config', json.dumps(status))
        self.assertEqual(status['rag_knowledge']['matches'][0]['rule_id'], 'NET-IF-001')
        self.assertEqual(status['rag_knowledge']['role'], 'reference_only_not_current_observation')

    def test_qwen_port_status_uses_all_live_ports_without_unrelated_config_or_rag(self):
        self.live['devices'][0]['interfaces'].append({'name': 'e1', 'status': 'up',
                                                       'connected_to': 'SW1'})
        context = build_live_context(self.root, self.live, now=self.now)
        context['configuration']['nodes'][0]['ospf'] = {'routes': 'x' * 20000}
        context['rag_knowledge'] = {'matches': [{'rule_id': 'NET-IF-001',
            'title': 'Reference', 'category': 'IFX', 'text': 'x' * 1000}]}
        evidence = json.loads(compact_qwen_context(context, 'Kiểm tra trạng thái các cổng của R1'))
        self.assertEqual(evidence['question_scope'], 'EVE port status')
        self.assertEqual(evidence['eve_observations']['devices'][0]['ports'], [
            {'name': 'e0', 'status': 'down'},
            {'name': 'e1', 'status': 'up', 'connected_to': 'SW1'}])
        self.assertNotIn('nodes', evidence['configuration'])
        self.assertNotIn('rag_knowledge', evidence)
        self.assertLessEqual(len(json.dumps(evidence, ensure_ascii=False, separators=(',', ':'))), 5000)

    def test_qwen_network_port_question_includes_down_port_on_up_device(self):
        self.live['devices'][0]['status'] = 'up'
        self.live['devices'][0]['interfaces'] = [{'name': 'e0', 'status': 'up'},
                                                  {'name': 'e1', 'status': 'down'}]
        context = build_live_context(self.root, self.live, now=self.now)
        evidence = json.loads(compact_qwen_context(context, 'Cổng nào đang DOWN trên EVE?'))
        self.assertEqual(evidence['question_scope'], 'EVE port status')
        self.assertEqual(evidence['eve_observations']['devices'][0]['problem_ports'],
                         [{'name': 'e1', 'status': 'down'}])

    def test_qwen_ip_question_keeps_ip_without_unrelated_ospf(self):
        context = build_live_context(self.root, self.live, now=self.now)
        node = context['configuration']['nodes'][0]
        node['ospf'] = {'routes': 'x' * 20000}
        node['interfaces'] = [{'name': 'e0', 'ip_address': '10.0.0.1',
                               'subnet_mask': '255.255.255.0', 'status': 'up'}]
        evidence = json.loads(compact_qwen_context(context, 'IP của R1 là gì?'))
        record = evidence['configuration']['nodes'][0]
        self.assertEqual(record['interfaces'][0]['ip_address'], '10.0.0.1')
        self.assertNotIn('ospf', record)

    def test_failed_api_preserves_error_without_report_fallback(self):
        with patch("chatbot.realtime_chat.call_llm", return_value=(None, {"status": "api_error", "error": "HTTP 429"})):
            result = ask_chatbot("R1?", root=self.root, live=self.live, data={"findings": "DO_NOT_USE"})
        self.assertEqual(result["mode"], "llm_error")
        self.assertIn("HTTP 429", result["answer"])
        self.assertEqual(result["llm"]["error"], "HTTP 429")

    def test_issue_question_retrieves_live_findings_incidents_and_rag(self):
        (self.root/"rules").mkdir()
        (self.root/"rules/catalog_2000_rag.jsonl").write_text(json.dumps({
            "rule_id": "NET-IF-001", "category": "IFX", "title": "Interface down",
            "text": "NET-IF-001: kiểm tra shutdown và cổng đối diện; đây là hướng xử lý tham khảo.",
            "runtime_adapter": "NET-IF-001",
            "current_topology_scope": "current_topology_match",
        }, ensure_ascii=False) + "\n", encoding="utf-8")
        (self.root/"rules/rules.json").write_text(json.dumps({
            "rules": [{"id": "NET-IF-001", "name": "Interface operational state"}]}))
        self.live["live_findings"] = {
            "generated_at_utc": self.now.isoformat(),
            "summary": {"fail": 1},
            "findings": [{"rule_id": "NET-IF-001", "device": "R1", "status": "FAIL",
                          "expected": "up", "actual": "down"},
                         {"rule_id": "NET-IF-001", "device": "R2", "status": "FAIL",
                          "expected": "up", "actual": "down"}],
        }
        (self.root/"json/live_incidents.json").write_text(json.dumps({
            "monitor": {"state": "HEALTHY", "source_collected_at_utc": self.now.isoformat()},
            "summary": {"ONGOING": 1},
            "incidents": [{"incident_id": "INC-1", "rule_id": "NET-IF-001",
                           "device": "r1", "state": "ONGOING"},
                          {"incident_id": "INC-2", "rule_id": "NET-IF-001",
                           "device": "r2", "state": "ONGOING"}],
        }))
        captured = {}
        def fake_llm(query, grounded_context, **kwargs):
            captured.update(json.loads(grounded_context))
            return "Có finding NET-IF-001.", {"status": "ok"}
        with patch("chatbot.realtime_chat.call_llm", side_effect=fake_llm):
            answer = ask_chatbot("R1 NET-IF-001 down vì sao?", root=self.root, live=self.live)
        self.assertEqual(answer["rag_hits"][0]["rule_id"], "NET-IF-001")
        self.assertEqual(len(captured["rule_findings"]["findings"]), 1)
        self.assertEqual(len(captured["live_incidents"]["incidents"]), 1)
        self.assertEqual(captured["rule_findings"]["findings"][0]["actual"], "down")
        self.assertEqual(captured["live_incidents"]["incidents"][0]["incident_id"], "INC-1")
        self.assertEqual(captured["rag_knowledge"]["matches"][0]["rule_id"], "NET-IF-001")
        self.assertEqual(captured["runtime_rule_definitions"]["rules"][0]["id"], "NET-IF-001")
        self.assertNotIn("DO_NOT_USE", json.dumps(captured))

    def test_baseline_is_selected_only_for_comparison_questions(self):
        (self.root/"json/baseline.json").write_text(json.dumps({
            "nodes": [{"name": "R1", "ip": "10.0.0.9"}]}))
        ordinary, _, _ = build_answer_context(self.root, "R1 status?", self.live, now=self.now)
        comparison, _, _ = build_answer_context(self.root, "So sánh baseline R1", self.live, now=self.now)
        self.assertNotIn("baseline", ordinary)
        self.assertEqual(comparison["baseline"]["nodes"][0]["ip"], "10.0.0.9")

    def test_recent_alert_question_uses_events_for_the_requested_device(self):
        self.live["live_events"] = [
            {"device": "R2", "event_type": "DEVICE_DOWN", "created_at_utc": self.now.isoformat()},
            {"device": "R1", "event_type": "PORT_DOWN", "created_at_utc": self.now.isoformat()},
        ]
        context, sources, _ = build_answer_context(self.root, "Cảnh báo R1 mới nhất?",
                                                    self.live, now=self.now)
        self.assertEqual([event["device"] for event in context["recent_events"]["events"]], ["R1"])
        self.assertEqual(sources["events"]["source"], "LiveMonitor.payload.live_events")

    def test_full_history_and_fixed_openai_request(self):
        history = [{"role": "user", "text": str(i)+"x"*1000} for i in range(12)]
        response = io.BytesIO(json.dumps({"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]}).encode())
        with patch.dict(os.environ, {}, clear=True), patch("urllib.request.urlopen", return_value=response) as request:
            text, meta = call_llm("new", "live-data", history=history, root=self.root)
        req = request.call_args.args[0]
        body = json.loads(req.data)
        self.assertEqual(req.full_url, BASE_URL+"/chat/completions")
        self.assertEqual(body["model"], MODEL)
        self.assertEqual(len(body["messages"]), 14)
        self.assertEqual(body["messages"][1]["content"], history[0]["text"])
        self.assertEqual(meta["status"], "ok")
        self.assertNotIn("api_key", meta)
        self.assertEqual(text, "OK")

    def test_http_failure_logs_detail_and_redacts_key(self):
        body = io.BytesIO(json.dumps({"error": {"message": "bad key test-secret", "code": "invalid_api_key"}}).encode())
        error = urllib.error.HTTPError(BASE_URL, 401, "Unauthorized", {"x-request-id": "req-test"}, body)
        with patch.dict(os.environ, {}, clear=True), patch("urllib.request.urlopen", side_effect=error):
            with self.assertLogs("toponetai.openai", level="ERROR") as logs:
                text, meta = call_llm("question", "context", root=self.root)
        output = " ".join(logs.output)
        self.assertIn("HTTP 401", output)
        self.assertIn("req-test", output)
        self.assertNotIn("test-secret", output)
        self.assertNotIn("test-secret", json.dumps(meta))
        self.assertIsNone(text)

    def test_settings_cannot_redirect_or_drop_timeout(self):
        (self.root/"json/llm_settings.json").write_text(json.dumps({"api_key": "wrong", "model": "qwen", "base_url": "http://localhost"}))
        with patch.dict(os.environ, {"NETTOPOAI_LLM_MODEL": "qwen", "OPENAI_BASE_URL": "http://localhost"}, clear=True):
            config = get_llm_config(self.root)
            self.assertEqual(config["model"], MODEL)
            self.assertEqual(config["api_key"], "test-secret")
            save_llm_settings({"api_key": "new-key"}, self.root)
            with self.assertRaises(ValueError):
                save_llm_settings({"base_url": "http://localhost"}, self.root)
            with self.assertRaises(ValueError):
                save_llm_settings({"model": "qwen"}, self.root)
        saved = (self.root/".env").read_text()
        self.assertIn("NETTOPOAI_LLM_TIMEOUT=180", saved)
        self.assertIn("CUSTOM_SETTING=keep", saved)
        self.assertNotIn("api_key", json.loads((self.root/"json/llm_settings.json").read_text()))

    def test_truncated_answer_is_not_reported_as_ok(self):
        response = io.BytesIO(json.dumps({"choices": [{"message": {"content": "partial"}, "finish_reason": "length"}]}).encode())
        with patch.dict(os.environ, {}, clear=True), patch("urllib.request.urlopen", return_value=response), self.assertLogs("toponetai.openai"):
            text, meta = call_llm("new", "data", root=self.root)
        self.assertEqual(text, "partial")
        self.assertEqual(meta["status"], "truncated")

    def test_authentication_quota_and_rate_errors_have_distinct_hints(self):
        for status, code, kind in ((401, 'invalid_api_key', 'authentication'),
                                   (429, 'insufficient_quota', 'quota'),
                                   (429, 'rate_limit_exceeded', 'rate_limit'),
                                   (404, 'model_not_found', 'access')):
            body = io.BytesIO(json.dumps({'error': {'code': code, 'message': 'Request failed'}}).encode())
            error = urllib.error.HTTPError(BASE_URL, status, 'Failed', {}, body)
            with patch.dict(os.environ, {}, clear=True), patch('urllib.request.urlopen', side_effect=error), self.assertLogs('toponetai.openai'):
                text, meta = call_llm('test', 'data', root=self.root)
            self.assertIsNone(text)
            self.assertEqual(meta['error_kind'], kind)
            self.assertTrue(meta['hint'])
            self.assertEqual(meta['key_source'], 'dotenv')

    def test_connection_failure_does_not_claim_api_key_is_invalid(self):
        with patch.dict(os.environ, {}, clear=True), patch('urllib.request.urlopen', side_effect=urllib.error.URLError('timeout')), self.assertLogs('toponetai.openai'):
            text, meta = call_llm('test', 'data', root=self.root)
        self.assertIsNone(text)
        self.assertEqual(meta['error_kind'], 'connection')
        self.assertNotIn('test-secret', json.dumps(meta))


if __name__ == "__main__":
    unittest.main()

