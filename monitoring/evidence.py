"""Map each rule to the actual measurement that can confirm it."""
import json
from datetime import datetime
from comparator.normalizer import node_id


def select_evidence(record, device):
    field, rule = str(record.get('field') or ''), record.get('rule_id')
    sources = device.get('observation_evidence') or {}
    if rule == 'NET-NODE-002' and field == 'host':
        actual = record.get('actual') or {}
        source = 'config' if isinstance(actual, dict) and actual.get('identity_basis') == 'mac' else \
            'power' if sources.get('power') else 'topology'
    elif field == 'status':
        source = 'power'
    elif field.endswith('connected_to'):
        source = 'topology'
    elif rule == 'NET-VPC-001':
        source = 'probe'
    elif field.endswith(('.status', '.admin_status', '.oper_status', '.protocol_status')):
        source = 'power' if device.get('power_status') == 'down' else 'probe'
    elif field.endswith('.ip_address') and any(p.get('ipv4_observed_at') and
            field == 'interfaces.' + str(p.get('name')) + '.ip_address' for p in device.get('interfaces', [])):
        source = 'probe'
    elif field in ('ip', 'subnet', 'gateway') and device.get('host_address_observed_at'):
        source = 'probe'
    else:
        source = 'config'
    at = sources.get(source)
    identity = (device.get('observation_ids') or {}).get(source) or json.dumps([device.get('uid'), source, at], separators=(',', ':'))
    return source, at, identity if at else None


def annotate_checks(report, snapshot, baseline=None, definitions=None):
    devices = snapshot.get('devices') or []
    # Host power and connected-port outages also need a lifecycle, even when
    # the old baseline recorded their status as "not_observed". Keep raw events
    # as history rather than a second unclassified active-alert stream.
    known_hosts = {node_id(h.get('name')) for group in (baseline or {}).get('nodes', [])
                   if group.get('id') == 'end_devices' for h in group.get('hosts', [])}
    checks = report.setdefault('checks', [])
    existing = {(node_id(r.get('device')), r.get('rule_id'), r.get('field')) for r in checks}
    definitions = definitions if definitions is not None else {'NET-NODE-003': {'severity': 'high'}, 'NET-IF-001': {'severity': 'high'}}
    for d in devices:
        name, uid = d.get('name'), d.get('uid')
        if 'NET-NODE-003' in definitions and d.get('type') == 'host' and node_id(name) in known_hosts and \
                (node_id(name), 'NET-NODE-003', 'status') not in existing:
            state = d.get('power_status')
            checks.append({'rule_id': 'NET-NODE-003', 'device': name, 'device_uid': uid, 'category': 'availability',
                'field': 'status', 'severity': definitions['NET-NODE-003']['severity'], 'status': 'FAIL' if state == 'down' else 'PASS' if state == 'up' else 'INSUFFICIENT_DATA',
                'expected': 'up', 'actual': state, 'message': 'Thiết bị đã tắt trên EVE' if state == 'down' else 'Trạng thái thiết bị trên EVE',
                'incident_key': 'NET-NODE-003:uid=' + str(uid) + ':status'})
        for p in d.get('interfaces', []):
            field = 'interfaces.' + str(p.get('name')) + '.status'
            if 'NET-IF-001' not in definitions or d.get('gateway_probe') or d.get('power_status') != 'up' or not (p.get('connected_to') or p.get('peers') or p.get('network_id')) or \
                    (node_id(name), 'NET-IF-001', field) in existing:
                continue
            state = p.get('status')
            checks.append({'rule_id': 'NET-IF-001', 'device': name, 'device_uid': uid, 'category': 'interface',
                'field': field, 'severity': definitions['NET-IF-001']['severity'], 'status': 'FAIL' if state == 'down' else 'PASS' if state == 'up' else 'INSUFFICIENT_DATA',
                'expected': 'up', 'actual': state, 'message': 'Cổng có kết nối đang DOWN' if state == 'down' else 'Trạng thái cổng có kết nối',
                'incident_key': 'NET-IF-001:uid=' + str(uid) + ':' + field})
    by_uid = {d['uid']: d for d in devices}
    by_name = {}
    for d in devices:
        by_name.setdefault(node_id(d.get('name')), []).append(d)
    keys = {r.get('incident_key') for r in checks}
    for old in (snapshot.get('incidents') or {}).get('incidents', []):
        if old.get('state') == 'RESOLVED' or old.get('rule_id') != 'NET-IP-008' or old.get('incident_key') in keys or old.get('evidence_source') != 'composite':
            continue
        try:
            members, values = [], []
            for prior in json.loads(old['evidence_id']):
                d = by_uid.get(prior['device_uid'], {})
                field = prior['field']
                source, at, identity = select_evidence(prior, d)
                if not identity:
                    break
                value = d.get('ip_address') if field == 'ip' else next((p.get('ip_address') for p in d.get('interfaces', [])
                    if 'interfaces.' + str(p.get('name')) + '.ip_address' == field), None)
                if value is None:
                    break
                members.append({**prior, 'evidence_source': source, 'evidence_at_utc': at, 'evidence_id': identity})
                values.append(value)
            if len(members) > 1 and len(members) == len(json.loads(old['evidence_id'])) and values.count(old.get('actual')) < 2:
                checks.append({**old, 'status': 'PASS', 'actual': values, 'evidence_source': 'composite',
                    'evidence_id': json.dumps(members, sort_keys=True), 'evidence_at_utc': min(m['evidence_at_utc'] for m in members)})
        except (ValueError, TypeError, KeyError):
            continue
    for row in report.get('checks') or []:
        if row.get('evidence_source') == 'composite' and row.get('status') == 'PASS':
            continue
        matches = [by_uid[row['device_uid']]] if row.get('device_uid') in by_uid else by_name.get(node_id(row.get('device')), [])
        if row.get('rule_id') == 'NET-IP-008':
            matches = [d for name in str(row.get('device')).split(',') for d in by_name.get(node_id(name), [])]
            members = []
            for device in matches:
                field = 'ip' if device.get('type') == 'host' else next(('interfaces.' + str(p['name']) + '.ip_address'
                    for p in device.get('interfaces', []) if p.get('ip_address') == row.get('actual')), row['field'])
                source, at, identity = select_evidence({'field': field}, device)
                if identity:
                    members.append({'device_uid': device['uid'], 'field': field, 'evidence_source': source,
                        'evidence_at_utc': at, 'evidence_id': identity})
            if len(members) == len(matches) and len(members) > 1:
                row.update(evidence_source='composite', evidence_id=json.dumps(members, sort_keys=True),
                    evidence_at_utc=min((m['evidence_at_utc'] for m in members), key=lambda at: datetime.fromisoformat(at.replace('Z', '+00:00')).timestamp()))
            else:
                row['status'] = 'INSUFFICIENT_DATA'
            continue
        if len(matches) == 1:
            device = matches[0]
            # Keep stable database keys while presenting topology names.
            row.setdefault('incident_key', ':'.join(str(row.get(k) or '') for k in ('rule_id', 'device', 'field')))
            row['device'] = device['name']
            source, at, identity = select_evidence(row, device)
            row.update(device_uid=device['uid'], evidence_source=source, evidence_at_utc=at, evidence_id=identity)
            if not identity and (row.get('status') in ('FAIL', 'WARNING', 'PASS') or
                    row.get('rule_id') == 'NET-NODE-002' and row.get('field') == 'host.mac_address'):
                row['status'] = 'INSUFFICIENT_DATA'
                row['message'] = 'Chưa có quan sát hợp lệ mới cho trường dữ liệu này; chưa kết luận phục hồi.'
        elif row.get('rule_id') == 'NET-NODE-002' and row.get('status') == 'PASS' and isinstance(row.get('actual'), dict) and row['actual'].get('presence') == 'absent':
            at = (snapshot.get('monitor') or {}).get('last_topology_update')
            row.update(evidence_source='topology', evidence_at_utc=at, evidence_id='absent:' + str(row.get('device_uid')) + ':' + str(at))
    report['findings'] = [r for r in report.get('checks', []) if r.get('status') in ('FAIL', 'WARNING')]
    report['insufficient_data'] = [r for r in report.get('checks', []) if r.get('status') == 'INSUFFICIENT_DATA']
    report['needs_review'] = [r for r in report.get('checks', []) if r.get('status') == 'NEEDS_REVIEW']
    summary = report.get('summary', {})
    summary['total_checks'] = len(checks)
    summary['needs_review'] = len(report['needs_review'])
    for name, status in [('pass', 'PASS'), ('fail', 'FAIL'), ('warning', 'WARNING'), ('insufficient_data', 'INSUFFICIENT_DATA')]:
        summary[name] = sum(r.get('status') == status for r in report.get('checks', []))
    summary['severity_counts'] = {severity: sum(r.get('severity') == severity for r in report['findings'])
                                  for severity in {r.get('severity') for r in report['findings']}}
    report['overall_status'] = 'ALERT' if summary.get('fail') else 'WARNING' if summary.get('warning') else \
        'INCOMPLETE' if summary.get('insufficient_data') or summary.get('needs_review') else 'OK'
    report['evidence_managed'] = True


def notification_current(record, snapshot, reminder=False):
    """Revalidate queued notifications without any extra network request."""
    if record.get('evidence_source') == 'composite':
        try:
            members = json.loads(record['evidence_id'])
            return bool(members) and all(notification_current({**record, **m, 'related_alerts': []}, snapshot, reminder) for m in members)
        except (ValueError, TypeError, KeyError):
            return False
    for related in record.get('related_alerts') or []:
        if related.get('evidence_id') and not notification_current(related, snapshot, reminder):
            return False
    if record.get('runtime_condition'):
        device = next((d for d in snapshot.get('devices', []) if d.get('uid') == record.get('device_uid')), {})
        if not record.get('evidence_id'):
            return False
        if record['runtime_condition'] == 'device_down' and device.get('status') != 'down':
            return False
        if record['runtime_condition'] == 'port_down' and not any(
                'interfaces.' + str(p.get('name')) + '.status' == record.get('field') and p.get('status') == 'down'
                for p in device.get('interfaces', [])):
            return False
    if not record.get('evidence_id'):
        return True  # Compatibility with archived/offline records.
    monitor = snapshot.get('monitor') or {}
    if monitor.get('state') != 'live':
        return False
    device = next((d for d in snapshot.get('devices', []) if d.get('uid') == record.get('device_uid')), None)
    if not device or not device.get('presence_confirmed'):
        return False
    if record.get('rule_id') == 'NET-NODE-002':
        if reminder and device.get('power_status') != 'up':
            return False
        actual = record.get('actual') or {}
        if isinstance(actual, dict) and actual.get('observation_episode') != device.get('observation_episode'):
            return False
    _, _, identity = select_evidence(record, device)
    if identity != record['evidence_id']:
        return False
    current = next((r for r in (snapshot.get('incidents') or {}).get('incidents', []) if r.get('incident_id') == record.get('incident_id')), None)
    return current is None or current.get('state') != 'RESOLVED'
