"""Read-only adapters for the *actual* NetTopoAI Phase 1/2A JSON + SQLite schemas.

No imports from Collector or Rule Engine. These adapters never modify monitoring files.
"""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TZ_VN = timezone(timedelta(hours=7))
OPEN_STATES = {"NEW", "ONGOING"}


def load_json(path: Path) -> tuple[dict | None, str | None]:
    try:
        with path.open('r', encoding='utf-8-sig') as f:
            item = json.load(f)
        if not isinstance(item, dict):
            return None, f'{path.name} không phải JSON object'
        return item, None
    except FileNotFoundError:
        return None, f'Chưa có {path.name}'
    except (OSError, ValueError, UnicodeError) as e:
        return None, f'Không đọc được {path.name}: {type(e).__name__}: {e}'


def parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        ts = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)
    except ValueError:
        return None


def display_time(value: Any) -> str:
    ts = parse_timestamp(value)
    return ts.astimezone(TZ_VN).strftime('%d/%m/%Y %H:%M:%S') if ts else 'Chưa có'


def source_health(actual: dict | None, findings: dict | None, *, max_age_minutes: int = 20,
                  now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    stamp = (actual or {}).get('metadata', {}).get('collected_at_utc')
    if not stamp and findings:
        stamp = findings.get('actual_collected_at_utc')
    dt = parse_timestamp(stamp)
    if dt is None:
        return {'state': 'UNKNOWN', 'age_minutes': None, 'reason': 'Chưa có thời gian thu thập xác thực', 'timestamp': stamp}
    age = (now - dt).total_seconds() / 60
    if age < -2:
        return {'state': 'CLOCK_SKEW', 'age_minutes': round(age, 1),
                'reason': 'Đồng hồ máy / timestamp ở tương lai', 'timestamp': stamp}
    if age > max_age_minutes:
        return {'state': 'STALE', 'age_minutes': round(age, 1),
                'reason': f'Snapshot đã quá {max_age_minutes} phút', 'timestamp': stamp}
    return {'state': 'FRESH', 'age_minutes': round(max(age, 0), 1),
            'reason': 'Dữ liệu còn trong thời hạn quan sát', 'timestamp': stamp}


def pipeline_sync(actual: dict | None, findings: dict | None,
                  incidents: dict | None) -> dict:
    """Compare snapshot IDs through source timestamps, not JSON file mtimes."""
    observed = parse_timestamp(((actual or {}).get('metadata') or {}).get('collected_at_utc'))
    checked = parse_timestamp((findings or {}).get('actual_collected_at_utc'))
    monitored = parse_timestamp(((incidents or {}).get('monitor') or {}).get('source_collected_at_utc'))
    compare_current = observed is not None and checked is not None and observed == checked
    monitor_current = checked is not None and monitored is not None and checked == monitored
    return {'compare_current': compare_current, 'monitor_current': monitor_current,
            'observed_at': observed, 'checked_at': checked, 'monitored_at': monitored}


def flatten_devices(actual: dict | None) -> list[dict]:
    """Include Server_Farm as a host, preserve unknown vs down semantics."""
    result = []
    for node in (actual or {}).get('nodes') or []:
        if not isinstance(node, dict):
            continue
        if node.get('id') == 'end_devices':
            for host in node.get('hosts') or []:
                if isinstance(host, dict) and host.get('name'):
                    result.append({**host, 'name': host['name'], 'id': host['name'],
                                   'type': 'host', 'device_group': 'end_devices',
                                   'status': str(host.get('status') or 'not_observed')})
        elif node.get('name'):
            result.append({**node, 'id': str(node.get('id') or node['name']),
                           'type': node.get('type') or 'unknown', 'device_group': 'network',
                           'status': str(node.get('status') or 'not_observed')})
    return result


def status_of(device: dict) -> str:
    val = str(device.get('status') or 'not_observed').lower()
    if val == 'up': return 'UP'
    if val == 'down': return 'DOWN'
    return 'UNKNOWN'


def index_devices(devices: list[dict]) -> dict[str, dict]:
    return {x['name']: x for x in devices}


def canonical_device(value: str, names: set[str]) -> str | None:
    aliases = {'IT': 'VPC_IT', 'KT': 'VPC_KT', 'GUESS': 'VPC_GUESS'}
    value = value.strip()
    if value in aliases:
        value = aliases[value]
    if value in names: return value
    normalized = value.casefold().replace(' ', '_')
    return next((x for x in names if x.casefold().replace(' ', '_') == normalized), None)


def edges_for_devices(devices: list[dict]) -> list[tuple[str, str]]:
    names = {x['name'] for x in devices}
    edges: set[tuple[str, str]] = set()
    for node in devices:
        for iface in (node.get('interfaces') or []):
            if not isinstance(iface, dict):
                continue
            dest = iface.get('connected_to')
            if not isinstance(dest, str):
                continue
            # Example: 'Core_Switch (e0/0)' / 'IT (eth0)'.
            match = re.match(r'^\s*(.*?)\s*\([^()]*\)\s*$', dest)
            peer = canonical_device(match.group(1) if match else dest, names)
            if peer and peer != node['name']:
                edges.add(tuple(sorted((node['name'], peer))))
    return sorted(edges)


def display_ip(device: dict) -> str:
    if device.get('type') == 'host':
        val = device.get('ip')
        if val is not None: return str(val)
    rows = [x.get('ip_address') for x in device.get('interfaces') or []
            if isinstance(x, dict) and x.get('ip_address')]
    return ', '.join(str(x) for x in rows[:2]) + ('…' if len(rows) > 2 else '') if rows else 'Chưa quan sát'


def resolve_actual_path(root: Path, folder: Path) -> Path:
    """Use the configured user snapshot, never assume Auto_Collect.json."""
    import os
    configured = os.getenv('NETTOPO_ACTUAL_JSON', '').strip()
    if not configured:
        settings = load_json(root / 'monitoring' / 'live_settings.json')[0] or {}
        configured = str(settings.get('actual_json') or '').strip()
    if configured:
        candidate = Path(configured)
        candidate = candidate if candidate.is_absolute() else folder / candidate.name
        if candidate.is_file():
            return candidate
    excluded = {'baseline.json', 'findings.json', 'differences.json', 'incidents.json',
                'live_state.json', 'live_configs.json', 'live_actual.json', 'live_findings.json'}
    candidates = [p for p in folder.glob('*.json') if p.name not in excluded]
    for preferred in ('Auto_Collect.json', 'huuhieu.json'):
        if (folder / preferred).is_file():
            return folder / preferred
    return max(candidates, key=lambda p: p.stat().st_mtime_ns, default=folder / 'Auto_Collect.json')


def active_incidents(incidents: list[dict]) -> list[dict]:
    return [r for r in incidents if str(r.get('state') or '').upper() in OPEN_STATES]


def incidents_by_device(incidents: list[dict]) -> dict[str, list[dict]]:
    result: dict[str, list[dict]] = {}
    for row in active_incidents(incidents):
        dev = str(row.get('device') or '')
        if dev:
            result.setdefault(dev.casefold(), []).append(row)
    return result


def read_incident_db(dbpath: Path) -> tuple[dict | None, str | None]:
    """Optional safe fallback if Monitor has created SQLite but not incidents.json.

    Never creates a database or updates a record; true SQLite read-only mode.
    """
    if not dbpath.is_file():
        return None, 'Chưa có incidents.db'
    try:
        uri = dbpath.resolve().as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as connection:
            connection.row_factory = sqlite3.Row
            incidents = []
            for row in connection.execute('SELECT * FROM incidents ORDER BY updated_at_utc DESC LIMIT 10000'):
                item = dict(row)
                for raw_key, dst in [('expected_json', 'expected'), ('actual_json', 'actual')]:
                    raw = item.pop(raw_key, None)
                    try: item[dst] = json.loads(raw) if raw else None
                    except (ValueError, TypeError): item[dst] = raw
                incidents.append(item)
            events = []
            for row in connection.execute('''SELECT e.*, i.device, i.rule_id FROM events e
              JOIN incidents i ON i.incident_id=e.incident_id
              ORDER BY e.event_id DESC LIMIT 100'''):
                item = dict(row)
                raw = item.pop('detail_json', None)
                try: item['detail'] = json.loads(raw) if raw else None
                except (ValueError, TypeError): item['detail'] = raw
                events.append(item)
            scans = connection.execute('SELECT COUNT(*) FROM scans').fetchone()[0]
        counts = {s: sum(1 for r in incidents if r.get('state') == s)
                  for s in ('NEW', 'ONGOING', 'RESOLVED')}
        counts.update(open=counts['NEW'] + counts['ONGOING'],
                      all=len(incidents), scans_processed=scans, events_logged=len(events))
        return {'schema': 'nettopoai.incidents.v1', 'summary': counts,
                'incidents': incidents, 'recent_events': events,
                'notifications': [], 'monitor': {'state': 'JSON_MISSING_DB_FALLBACK',
                 'reason': 'Đang xem lịch sử SQLite; chưa có incidents.json mới nhất',
                 'safe_to_process': False}}, None
    except (sqlite3.Error, OSError, ValueError) as e:
        return None, f'Không đọc được SQLite: {type(e).__name__}: {e}'


def load_dashboard(root: Path = ROOT) -> dict:
    folder = root / 'json'
    values = {}
    errors: list[str] = []
    actual_path = resolve_actual_path(root, folder)
    for name, path in {
        'actual': actual_path,
        'baseline': folder / 'baseline.json',
        'findings': folder / 'findings.json',
        'differences': folder / 'differences.json',
        'incidents': folder / 'incidents.json',
    }.items():
        values[name], error = load_json(path)
        if error: errors.append(error)
    if values['incidents'] is None:
        fallback, error = read_incident_db(folder / 'incidents.db')
        if fallback:
            values['incidents'] = fallback
        elif error and (folder / 'incidents.db').exists():
            errors.append(error)
    actual, findings, incidents = values['actual'], values['findings'], values['incidents']
    values['devices'] = flatten_devices(actual)
    values['edges'] = edges_for_devices(values['devices'])
    # Runtime overlay is independent of the heavyweight full configuration snapshot.
    from monitoring.live_monitor import read_json, expire_payload
    import os
    runtime = read_json(folder / 'live_state.json')
    configured_enabled = read_json(root / 'monitoring/live_settings.json').get('enabled', True)
    enabled = os.getenv('NETTOPO_LIVE_ENABLED', '1' if configured_enabled else '0').lower() not in ('0', 'false', 'no')
    if enabled:
        values['archived_incidents'] = values['incidents']
        values['archived_findings'] = values['findings']
        values['incidents'] = read_json(folder / 'live_incidents.json', {
            'source': 'live', 'incidents': [], 'recent_events': [],
            'monitor': {'state': 'CONNECTING', 'safe_to_process': False}})
        values['findings'] = read_json(folder / 'live_findings.json', {'findings': [], 'checks': []})
        values['alert_source'] = 'live'
    if runtime and enabled and runtime.get('monitor', {}).get('initialized'):
        runtime = expire_payload(runtime)
        values['devices'] = runtime.get('devices', values['devices'])
        values['edges'] = runtime.get('edges', values['edges'])
        values['monitor'] = runtime.get('monitor', {})
        values['live_events'] = runtime.get('live_events', [])
        values['notification_feed'] = runtime.get('notification_feed', [])
        values['live_findings'] = runtime.get('live_findings')
        # All current counters and filters use the same live report.
        values['findings'] = values['live_findings'] or values['findings']

    values['health'] = source_health(actual, values['findings'])
    values['pipeline'] = pipeline_sync(actual, values['findings'], values['incidents'])
    values['errors'] = errors
    values['actual_filename'] = actual_path.name
    values['root'] = root
    return values
