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


def compact_qwen_context(context: dict, query: str) -> str:
    """Bound the evidence sent to the Qwen server's 6144 input-token window.

    Prefer current EVE status for status questions and selected configuration for
    configuration questions. RAG stays reference material, never live evidence.
    """
    folded = normalize_text(query)
    names = _named_devices(query, context)
    status_question = bool(re.search(r'\b(?:down|up|status)\b', folded)) or any(
        word in folded for word in ('trang thai', 'tinh trang', 'thiet bi nao'))
    port_question = bool(re.search(r'\b(?:cong|ports?|interfaces?)\b', folded))
    config_question = (bool(names) and not status_question) or any(word in folded for word in
        ('cau hinh', 'ospf', 'route', 'ip ', 'vlan', 'nat', 'firewall', 'gateway', 'subnet'))
    port_status_question = status_question and port_question
    troubleshooting_question = _mentions(query, ('lỗi', 'sự cố', 'nguyên nhân', 'vì sao',
        'tại sao', 'chẩn đoán', 'khắc phục', 'cảnh báo', 'troubleshoot'))
    interface_config_question = port_question or bool(re.search(r'\b(?:ip|subnet|vlan)\b', folded))
    ospf_question = 'ospf' in folded
    route_question = 'route' in folded or 'dinh tuyen' in folded
    nat_question = 'nat' in folded
    firewall_question = 'firewall' in folded
    gateway_question = 'gateway' in folded
    config = context['configuration']
    observed = context['eve_observations']
    result = {
        'question_scope': 'EVE port status' if port_status_question else
                          'EVE status' if status_question else 'collected configuration' if config_question else 'general',
        'observed_for_request_at': context['observed_for_request_at'],
        'configuration': {k: config.get(k) for k in ('source', 'error', 'freshness', 'collection_interval_seconds')},
        'eve_observations': {k: observed.get(k) for k in ('source', 'available', 'freshness', 'status_interval_seconds')},
    }
    devices = observed.get('devices') or []
    if status_question or names:
        selected = [d for d in devices if not names or str(d.get('name') or '').casefold() in names]
        rows = []
        for device in selected:
            row = {k: device.get(k) for k in ('name', 'status', 'power_status', 'status_reason',
                                              'live_last_checked', 'status_freshness', 'config_status', 'config_updated_at')
                   if device.get(k) is not None}
            if port_status_question and names:
                ports = device.get('interfaces') or []
                row['ports'] = [{k: port.get(k) for k in ('name', 'status', 'connected_to')
                                 if port.get(k) is not None} for port in ports[:16]]
                if len(ports) > 16:
                    row['omitted_port_count'] = len(ports) - 16
            elif port_status_question or names or str(device.get('status') or '').lower() in ('down', 'unknown'):
                row['problem_ports'] = [{k: port.get(k) for k in ('name', 'status', 'connected_to') if port.get(k) is not None}
                                        for port in device.get('interfaces') or []
                                        if str(port.get('status') or '').lower() in ('down', 'unknown')][:8]
            rows.append(row)
        result['eve_observations']['device_count'] = len(devices)
        result['eve_observations']['devices'] = rows
    if config_question:
        nodes = config.get('nodes') or []
        selected = [node for node in nodes if isinstance(node, dict) and
                    (not names or str(node.get('name') or '').casefold() in names)]
        if names:
            fields = ('id', 'name', 'type', 'os', 'interfaces', 'ospf', 'static_routes',
                      'gateways', 'nat_rules', 'firewall_rules')
            records = []
            for node in selected[:2]:
                focused = any((interface_config_question, ospf_question, route_question,
                               nat_question, firewall_question, gateway_question))
                if focused:
                    wanted = ['id', 'name', 'type']
                    if ospf_question or route_question:
                        wanted.append('ospf')
                    if route_question:
                        wanted.append('static_routes')
                    if gateway_question:
                        wanted.append('gateways')
                    if nat_question:
                        wanted.append('nat_rules')
                    if firewall_question:
                        wanted.append('firewall_rules')
                    record = {k: node[k] for k in wanted if k in node}
                    if interface_config_question:
                        ports = node.get('interfaces') or []
                        record['interfaces'] = [{k: port[k] for k in
                            ('name', 'ip_address', 'subnet_mask', 'vlan_id', 'connected_to', 'status')
                            if k in port} for port in ports[:16] if isinstance(port, dict)]
                        if len(ports) > 16:
                            record['omitted_port_count'] = len(ports) - 16
                else:
                    record = {k: node[k] for k in fields if k in node}
                if len(json.dumps(record, ensure_ascii=False)) > 2200 and not focused:
                    # Preserve device identity and the most useful configuration
                    # fields; report that the full record was omitted.
                    record = {k: node[k] for k in ('id', 'name', 'type', 'ospf', 'static_routes', 'gateways') if k in node}
                    ports = node.get('interfaces') or []
                    record['interfaces'] = [{k: p[k] for k in ('name', 'ip', 'ipv4', 'status', 'vlan_id') if k in p}
                                            for p in ports[:12] if isinstance(p, dict)]
                    record['detail_limited'] = True
                records.append(record)
            result['configuration']['nodes'] = records
        else:
            result['configuration']['node_names'] = [str(n.get('name') or n.get('id') or '')
                                                     for n in selected if isinstance(n, dict)]
            result['configuration']['detail_limited'] = 'Ask about a named device for detailed configuration.'
    hits = (context.get('rag_knowledge') or {}).get('matches') or []
    if hits and (not port_status_question or troubleshooting_question) and (
            status_question or config_question or RULE_ID_RE.search(query) or _mentions(query, ISSUE_WORDS)):
        result['rag_knowledge'] = {'role': 'reference_only_not_current_observation',
            'matches': [{k: hit.get(k) for k in ('rule_id', 'title', 'runtime_adapter', 'category')}
                        | {'excerpt': str(hit.get('text') or '')[:350]} for hit in hits[:2]]}
    # Keep the complete JSON well formed; remove lower-priority details if needed.
    def serialized():
        return json.dumps(result, ensure_ascii=False, separators=(',', ':'))
    if len(serialized()) > 5000 and result.get('rag_knowledge'):
        result['rag_knowledge']['matches'] = result['rag_knowledge']['matches'][:1]
    if len(serialized()) > 5000 and result['eve_observations'].get('devices'):
        result['eve_observations']['devices'] = [
            {k: d.get(k) for k in ('name', 'status', 'power_status', 'live_last_checked',
                                  'ports', 'omitted_port_count', 'problem_ports') if k in d}
            for d in result['eve_observations']['devices']]
        result['eve_observations']['detail_limited'] = True
    if len(serialized()) > 5000 and 'nodes' in result['configuration']:
        result['configuration']['nodes'] = [{k: node.get(k) for k in ('name', 'id', 'type', 'ospf', 'static_routes') if k in node}
                                            for node in result['configuration']['nodes']]
        result['configuration']['detail_limited'] = True
    if len(serialized()) > 5000 and port_status_question:
        for device in result['eve_observations'].get('devices', []):
            if 'ports' in device:
                device['ports'] = [{k: port.get(k) for k in ('name', 'status') if k in port}
                                   for port in device['ports']]
        result['eve_observations']['detail_limited'] = True
    if len(serialized()) > 5000:
        result['eve_observations']['devices'] = [{k: d.get(k) for k in ('name', 'status', 'power_status', 'live_last_checked') if k in d}
                                                 for d in result['eve_observations'].get('devices', [])]
        result['eve_observations']['detail_limited'] = True
    if len(serialized()) > 5000:
        result.pop('rag_knowledge', None)
        result['rag_omitted_for_input_limit'] = True
    if len(serialized()) > 5000:
        result['configuration'].pop('nodes', None)
        result['configuration']['detail_limited'] = True
    rows = result['eve_observations'].get('devices', [])
    if len(serialized()) > 5000 and rows:
        result['eve_observations']['devices'] = [{k: d.get(k) for k in ('name', 'status') if k in d} for d in rows]
        result['eve_observations']['detail_limited'] = True
    while len(serialized()) > 5000 and result['eve_observations'].get('devices'):
        result['eve_observations']['devices'].pop()
        result['eve_observations']['omitted_device_count'] = len(rows) - len(result['eve_observations']['devices'])
    if len(serialized()) > 5000:
        result['configuration'].pop('node_names', None)
        result['configuration']['detail_limited'] = True
    return serialized()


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
    grounded_context = compact_qwen_context(context, query) if provider == 'qwen' else json.dumps(context, ensure_ascii=False)
    if provider == 'qwen':
        sent_ids = {hit.get('rule_id') for hit in
                    (json.loads(grounded_context).get('rag_knowledge') or {}).get('matches', [])}
        rag_hits = [hit for hit in rag_hits if hit.get('rule_id') in sent_ids]
        if 'rag' in sources:
            sources['rag']['count'] = len(rag_hits)
            sources['rag']['rule_ids'] = [hit['rule_id'] for hit in rag_hits]
    text, meta = call_llm(query, grounded_context, history=history, root=root, provider=provider)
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

