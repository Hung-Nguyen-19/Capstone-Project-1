"""Select current network evidence and relevant RAG references for each chat turn."""
from __future__ import annotations
import copy
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from dashboard.data_access import load_json, parse_timestamp
from dashboard.llm_client import call_llm
from dashboard.rag_engine import get_rag_index, normalize_text

STATUS_FIELDS = ("id", "uid", "name", "type", "status", "power_status", "reachability",
                 "status_reason", "live_last_checked", "gateway_probe", "config_status",
                 "config_error", "config_updated_at")
PORT_FIELDS = ("name", "device_interface", "status", "connected_to", "vlan_id", "parent_interface")
ISSUE_WORDS = ("lỗi", "sự cố", "cảnh báo", "bất thường", "hỏng", "không hoạt động",
               "mất kết nối", "nguyên nhân", "chẩn đoán", "sai", "lệch", "vấn đề",
               "trạng thái", "tình trạng", "ổn không", "fault", "incident", "finding",
               "alert", "warning", "fail", "down", "problem", "issue", "status", "health",
               "thiết bị lạ", "end device lạ", "vpc lạ", "không có trong baseline")
BASELINE_WORDS = ("baseline", "kỳ vọng", "mong muốn", "đúng thiết kế", "so sánh",
                  "sai cấu hình", "lệch cấu hình", "expected", "compare", "drift")
HISTORY_WORDS = ("lịch sử", "đã khắc phục", "đã giải quyết", "resolved", "history")
EVENT_WORDS = ("sự kiện", "event", "mới nhất", "gần đây", "vừa xảy ra", "thông báo",
               "notification", "alert", "cảnh báo", "lịch sử")
RULE_ID_RE = re.compile(r"\b(?:NTA2?-[A-Z0-9]+-\d+|NET-[A-Z0-9]+-\d+)\b", re.I)


def freshness(stamp, max_age, now):
    parsed = parse_timestamp(stamp)
    if not parsed:
        return {"state": "UNKNOWN", "timestamp": stamp}
    age = (now - parsed).total_seconds()
    state = "CLOCK_SKEW" if age < -5 else "STALE" if age > max_age else "FRESH"
    return {"state": state, "timestamp": stamp, "age_seconds": round(age, 1)}


def build_live_context(root: Path, live=None, *, now=None):
    now = now or datetime.now(timezone.utc)
    actual, error = load_json(Path(root) / "json/Auto_Collect.json")
    live = live or {}
    meta = live.get("monitor") or {}
    config_interval = float(meta.get("full_config_interval") or 180)
    status_interval = float(meta.get("status_interval") or 30)
    stamp = (actual or {}).get("metadata", {}).get("collected_at_utc")
    status_age = freshness(meta.get("last_update"), float(meta.get("stale_after") or 60), now)
    available = bool(meta.get("enabled") and meta.get("initialized") and meta.get("state") == "live" and status_age["state"] == "FRESH")
    runtime = []
    for device in live.get("devices") or []:
        row = {k: copy.deepcopy(device[k]) for k in STATUS_FIELDS if k in device}
        row["config_freshness"] = freshness(device.get("config_updated_at"), config_interval * 2, now)
        row["status_freshness"] = freshness(device.get("live_last_checked"), float(meta.get("stale_after") or 60), now)
        row["interfaces"] = []
        for port in device.get("interfaces") or []:
            item = {k: copy.deepcopy(port[k]) for k in PORT_FIELDS if k in port}
            item["sub_interfaces"] = [{k: sub[k] for k in PORT_FIELDS if k in sub} for sub in port.get("sub_interfaces") or []]
            if not available:
                item["status"] = "unknown"
                for sub in item["sub_interfaces"]:
                    sub["status"] = "unknown"
            row["interfaces"].append(item)
        if not available:
            row.update(status="unknown", power_status="unknown", reachability=None,
                       status_reason="Không có quan sát EVE còn hạn cho lượt này", gateway_probe=None)
        runtime.append(row)
    return {
        "observed_for_request_at": now.isoformat(),
        "configuration": {"source": "json/Auto_Collect.json", "error": error,
                          "freshness": freshness(stamp, config_interval * 2, now),
                          "collection_interval_seconds": config_interval,
                          "nodes": (actual or {}).get("nodes") or [],
                          "note": "Cấu hình đã thu; không dùng status trong cấu hình để suy ra trạng thái hiện tại. Timestamp toàn file không chứng minh mọi thiết bị vừa được thu lại; xem config_updated_at/config_status từng thiết bị. Không đưa network_segments kế hoạch thủ công vào."},
        "eve_observations": {"source": "EVE observations from LiveMonitor.payload (in memory)",
                             "available": available, "freshness": status_age,
                             "status_interval_seconds": status_interval, "devices": runtime},
    }


def _mentions(query, words):
    folded = normalize_text(query)
    return any(normalize_text(word) in folded for word in words)


def _named_devices(query, context):
    query_norm = normalize_text(query).replace('_', ' ')
    names = {str(row.get('name') or '') for row in context['configuration']['nodes']
             + context['eve_observations']['devices']}
    return {name.casefold() for name in names if name and
            re.search(r'(?<![a-z0-9])' + re.escape(normalize_text(name).replace('_', ' ')) +
                      r'(?![a-z0-9])', query_norm)}


def _matching_rows(rows, names, rule_ids):
    if not names and not rule_ids:
        return rows
    return [row for row in rows if
            (not names or str(row.get('device') or '').casefold() in names) and
            (not rule_ids or str(row.get('rule_id') or '').upper() in rule_ids)]


def _rag_references(query, history, root, *, finding_rule_ids=(), device=None):
    search_query = query
    if len(query.split()) <= 3:
        previous = next((str(turn.get('text') or '') for turn in reversed(history or [])
                         if isinstance(turn, dict) and turn.get('role') == 'user'), '')
        if previous:
            search_query = previous[:240] + ' ' + query
    hits = get_rag_index(root).search(search_query, rule_ids=list(finding_rule_ids),
                                      device=device, top_k=6)
    if not hits:
        return []
    explicit_ids = {rid.upper() for rid in RULE_ID_RE.findall(search_query)}
    cutoff = max(8.0, float(hits[0]['score']) * 0.6)
    chosen = [hit for hit in hits if
              ((hit['rule_id'].upper() in explicit_ids or
                str(hit.get('runtime_adapter') or '').upper() in explicit_ids) if explicit_ids else
               float(hit['score']) >= cutoff)][:3]
    return [{
        'rule_id': hit['rule_id'], 'title': hit['title'],
        'category': hit['category'], 'readiness': hit['readiness'],
        'scope': hit['scope'], 'runtime_adapter': hit['runtime_adapter'],
        'text': str(hit['text'])[:1100],
    } for hit in chosen]


def build_answer_context(root: Path, query: str, live=None, history=None, *, now=None,
                         base_context=None):
    """Route a question to current files; catalog matches are reference only."""
    now = now or datetime.now(timezone.utc)
    context = base_context if base_context is not None else build_live_context(root, live, now=now)
    names = _named_devices(query, context)
    rule_ids = {rid.upper() for rid in RULE_ID_RE.findall(query)}
    history_requested = _mentions(query, HISTORY_WORDS)
    issues = _mentions(query, ISSUE_WORDS) or history_requested or bool(names or rule_ids)
    sources = {
        'configuration': context['configuration']['freshness'],
        'status': context['eve_observations']['freshness'],
        'status_available': context['eve_observations']['available'],
    }
    finding_rule_ids = []

    if issues:
        report = (live or {}).get('live_findings')
        report_source = 'LiveMonitor.payload.live_findings'
        if not isinstance(report, dict):
            report, _ = load_json(Path(root) / 'json/live_findings.json')
            report_source = 'json/live_findings.json'
        if isinstance(report, dict):
            age = freshness(report.get('generated_at_utc'), 120, now)
            rows = _matching_rows(report.get('findings') or [], names, rule_ids)
            gaps = _matching_rows(report.get('insufficient_data') or [], names, rule_ids)
            context['rule_findings'] = {
                'source': report_source, 'freshness': age,
                'summary': report.get('summary') or {},
                'findings': rows[:12], 'insufficient_data': gaps[:6],
                'note': 'Rule Engine output; a FAIL/WARNING is evidence only for its stated check and timestamp.',
            }
            sources['findings'] = {'source': report_source, **age}
            if age['state'] == 'FRESH':
                finding_rule_ids = [str(row.get('rule_id') or '') for row in rows[:6]]

        incident_doc, _ = load_json(Path(root) / 'json/live_incidents.json')
        if isinstance(incident_doc, dict):
            monitor = incident_doc.get('monitor') or {}
            age = freshness(monitor.get('source_collected_at_utc'), 120, now)
            rows = incident_doc.get('incidents') or []
            if not history_requested:
                rows = [row for row in rows if str(row.get('state') or '').upper() in ('NEW', 'ONGOING')]
            rows = _matching_rows(rows, names, rule_ids)
            context['live_incidents'] = {
                'source': 'json/live_incidents.json', 'freshness': age,
                'monitor_state': monitor.get('state'),
                'summary': incident_doc.get('summary') or {},
                'incidents': rows[:12],
                'note': 'Incident lifecycle, not an independent measurement of current device status.',
            }
            sources['incidents'] = {'source': 'json/live_incidents.json', **age}

    if _mentions(query, BASELINE_WORDS):
        baseline, error = load_json(Path(root) / 'json/baseline.json')
        if isinstance(baseline, dict):
            nodes = baseline.get('nodes') or []
            if names:
                nodes = [node for node in nodes if str(node.get('name') or '').casefold() in names]
            context['baseline'] = {
                'source': 'json/baseline.json', 'error': error,
                'nodes': nodes[:18],
                'note': 'Expected design, never proof of current state.',
            }
            sources['baseline'] = {'source': 'json/baseline.json', 'available': True}

    if _mentions(query, EVENT_WORDS):
        events = (live or {}).get('live_events')
        event_source = 'LiveMonitor.payload.live_events'
        if not isinstance(events, list):
            events, _ = load_json(Path(root) / 'json/live_events.json')
            event_source = 'json/live_events.json'
        if isinstance(events, list):
            if names:
                events = [event for event in events if
                          str(event.get('device') or '').casefold() in names]
            events = sorted(events, key=lambda event: str(event.get('created_at_utc') or ''),
                            reverse=True)[:12]
            context['recent_events'] = {
                'source': event_source, 'events': events,
                'note': 'Event history; check its timestamp and current EVE observation before saying an outage persists.',
            }
            sources['events'] = {'source': event_source, 'count': len(events)}

    rag_hits = _rag_references(query, history, root, finding_rule_ids=finding_rule_ids,
                               device=next(iter(names)) if len(names) == 1 else None)
    runtime_rules = get_rag_index(root).runtime_rules
    related_ids = list(dict.fromkeys([*rule_ids, *finding_rule_ids]))
    definitions = [runtime_rules[rid] for rid in related_ids if rid in runtime_rules][:6]
    if definitions:
        context['runtime_rule_definitions'] = {
            'source': 'rules/rules.json', 'rules': definitions,
            'note': 'Executable check definitions; the catalog contains broader scenarios.',
        }
        sources['runtime_rules'] = {'source': 'rules/rules.json',
                                    'rule_ids': [str(row.get('id')) for row in definitions]}
    context['rag_knowledge'] = {
        'source': 'rules/catalog_2000_rag.jsonl',
        'role': 'troubleshooting_reference_only',
        'matches': rag_hits,
        'note': 'Catalog scenarios are not current findings and may require unsupported telemetry.',
    }
    sources['rag'] = {'source': 'rules/catalog_2000_rag.jsonl',
                      'count': len(rag_hits), 'rule_ids': [hit['rule_id'] for hit in rag_hits]}
    return context, sources, rag_hits


def answer_live(query: str, *, root: Path, live=None, history=None, use_llm=None, provider='openai'):
    if provider not in ('openai', 'qwen'):
        raise ValueError('provider must be openai or qwen')
    context = build_live_context(root, live)
    sources = {"configuration": context["configuration"]["freshness"],
               "status": context["eve_observations"]["freshness"],
               "status_available": context["eve_observations"]["available"]}
    rag_hits = []
    def result(answer, mode, llm):
        return {"answer": answer, "mode": mode, "llm": llm, "sources": sources,
                "rag_hits": [{k: hit[k] for k in ('rule_id', 'title', 'category', 'readiness', 'scope')}
                             for hit in rag_hits]}
    if not query.strip():
        return result("Hãy nhập câu hỏi về cấu hình hoặc trạng thái mạng hiện tại.", "empty", {})
    if use_llm is False:
        return result('Chưa gọi model vì yêu cầu đặt use_llm=false.', 'llm_disabled', {'status': 'disabled'})
    context, sources, rag_hits = build_answer_context(root, query, live, history, base_context=context)
    if not context["configuration"]["nodes"] and not context["eve_observations"]["devices"] and not rag_hits:
        return result("Chưa có cấu hình Auto_Collect hoặc quan sát EVE để trả lời. Kiểm tra collector.", "missing_live_data", {"status": "missing_data"})
    text, meta = call_llm(query, json.dumps(context, ensure_ascii=False), history=history, root=root, provider=provider)
    if not text:
        label = 'Qwen' if provider == 'qwen' else 'OpenAI GPT-6.2 Sol'
        answer = f'Không gọi được {label}. ' + meta.get('error', 'Xem lỗi tại terminal chạy app.py.')
        if meta.get('hint'):
            answer += '\n\n' + meta['hint']
        return result(answer, "llm_error", meta)
    warnings = []
    if sources["configuration"]["state"] != "FRESH":
        warnings.append("Cấu hình: " + sources["configuration"]["state"])
    if not sources["status_available"]:
        warnings.append("Trạng thái EVE chưa có quan sát còn hạn; không xác nhận realtime")
    if meta.get("status") == "truncated":
        warnings.append("Câu trả lời bị giới hạn độ dài")
    if warnings:
        text = "⚠ " + "; ".join(warnings) + ".\n\n" + text
    model = meta.get('model') or ('toponetai-qwen' if provider == 'qwen' else 'gpt-6.2-sol')
    return result(text, f'live:{provider}:{model}', meta)

