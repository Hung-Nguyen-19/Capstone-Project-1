"""Unified live EVE service: status, topology and full configuration.

All EVE REST calls are made by one :class:`EveAdapter` session. Network I/O
never runs under the state lock, and slow full-configuration rounds cannot
hold up the status loop. Runtime files and the configured full snapshot are
written atomically; ``baseline.json`` is never modified.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from .observations import CollectionDeferred, apply_port_evidence, merge_port
from .notifications import AlertNotifier
from .diagnostics import create_diagnostics, close_diagnostics
from comparator.normalizer import observed_mac

DEFAULTS = {'enabled': True, 'power_interval': 10, 'status_interval': 10, 'topology_interval': 30,
            'config_interval': 300, 'full_config_interval': 300,
            'new_device_window': 120, 'new_device_retry': 20,
            'stale_after': 20, 'port_stale_after': 25, 'probe_workers': 6, 'config_workers': 4,
            'merge_full_snapshot': True, 'auto_collect_loop': True, 'retry_after_error': 30,
            'actual_json': 'Auto_Collect.json', 'full_snapshot_path': 'json/Auto_Collect.json',
            'display_timezone': 'Asia/Ho_Chi_Minh'}


def utc():
    return datetime.now(timezone.utc).isoformat()


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return {} if default is None else default


def atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
        for attempt in range(5):
            try:
                os.replace(temp, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                # A Windows reader may briefly prevent an atomic replacement.
                time.sleep(.025 * (attempt + 1))
    finally:
        temp.unlink(missing_ok=True)


def flat(doc):
    return [h for n in doc.get('nodes', []) for h in
            ([{**v, 'type': 'host'} for v in n.get('hosts', [])] if n.get('id') == 'end_devices' else [n])]


def port_key(name):
    import re
    value = str(name or '').lower().replace(' ', '')
    return re.sub(r'^(?:tengigabitethernet|gigabitethernet|fastethernet|ethernet|eth|et|fa|gi)(?=\d)', 'e', value)


def edges_of(devices):
    import re
    names = {d['name'] for d in devices}
    edges = set()
    for d in devices:
        for p in d.get('interfaces', []):
            peers = p.get('peers')
            if peers is None:
                remote = re.sub(r'\s*\([^()]*\)\s*$', '', str(p.get('connected_to') or '')).strip()
                peers = [{'device': remote}]
            for peer in peers:
                other = peer.get('device')
                if other in names and other != d['name']:
                    edges.add(tuple(sorted((d['name'], other))))
    return sorted(edges)


def manual_document(devices):
    network, hosts = [], []
    for row in devices:
        d = copy.deepcopy(row)
        if row.get('type') == 'host' and row.get('uid'):
            d['observation_uid'] = row['uid']
        if d.get('config_stale'):
            # Runtime may be current while the saved IP/VLAN/OSPF configuration
            # is old. Keep identity and fresh runtime facts for the rules, but
            # do not re-stamp cached configuration as new failure evidence.
            identity = {'id', 'name', 'type', 'status', 'interfaces', 'collection_status', 'collection_error', 'gateway_probe', 'observation_uid', 'observation_episode', 'mac_address', 'mac_collection_status'}
            d = {k: v for k, v in d.items() if k in identity}
            if row.get('host_address_observed_at'):
                d.update({k: row[k] for k in ('ip_address', 'subnet', 'gateway') if k in row})
            def runtime_port(port):
                keys = {'name', 'status', 'admin_status', 'oper_status', 'protocol_status',
                        'shutdown', 'connected_to', 'network_id', 'peers', 'vlan_id', 'parent_interface'}
                result = {k: v for k, v in port.items() if k in keys}
                if port.get('ipv4_observed_at'):
                    result['ip_address'] = port.get('ip_address')
                if 'sub_interfaces' in port:
                    result['sub_interfaces'] = [runtime_port(sub) for sub in port['sub_interfaces']]
                return result
            d['interfaces'] = [runtime_port(port) for port in d.get('interfaces', [])]
        # volatile runtime metadata must not create thousands of comparison differences
        for k in list(d):
            if k.startswith('live_') or k in ('uid', 'new_device', 'power_status', 'reachability', 'status_reason', 'config_status', 'config_error'):
                d.pop(k)
        (hosts if d.get('type') == 'host' else network).append(d)
    if hosts:
        network.append({'id': 'end_devices', 'hosts': hosts, 'status': 'not_observed'})
    return {'metadata': {'source': 'live_eve_monitor', 'collected_at_utc': utc(),
                         'note': 'Per-device config_updated_at identifies collection age; no baseline copied'},
            'nodes': network}


def merge_full_snapshot(path, devices, *, inventory_complete=False):
    """Merge newly observed complete device records into the existing full JSON.

    The existing snapshot remains the source of configuration fields that are
    not present in a fast runtime observation. New devices are appended; a
    failed device collection never deletes its previous record.
    """
    path = Path(path)
    previous = read_json(path)
    if not isinstance(previous, dict) or not isinstance(previous.get('nodes'), list):
        return False
    incoming = {}
    def entry_key(row):
        uid = row.get('observation_uid') or row.get('uid')
        return 'uid:' + str(uid) if uid and (row.get('type') == 'host' or row.get('observation_uid')) else 'name:' + str(row.get('name') or '')
    volatile = {'uid', 'power_status', 'reachability', 'status_reason', 'config_status',
                'config_error', 'new_device', 'live_last_checked'}
    complete_names = set()
    for device in devices:
        if not device.get('name'):
            continue
        row = copy.deepcopy(device)
        if device.get('type') == 'host' and device.get('uid'):
            row['observation_uid'] = device['uid']
        if device.get('config_updated_at') and device.get('collection_status') not in ('failed', 'partial', 'not_collected'):
            complete_names.add(entry_key(row))
        for key in volatile:
            row.pop(key, None)
        incoming[entry_key(row)] = row

    def merge_device(old, fresh):
        complete = entry_key(fresh) in complete_names
        merged = copy.deepcopy(fresh) if complete else {**old, **fresh}
        old_ports = {str(p.get('name')): p for p in old.get('interfaces', []) if isinstance(p, dict) and p.get('name')}
        new_ports = []
        for port in fresh.get('interfaces', []) or []:
            if not isinstance(port, dict):
                continue
            key = str(port.get('name') or '')
            new_ports.append(merge_port(old_ports.get(key, {}), port, complete=complete))
        if new_ports:
            merged['interfaces'] = new_ports
        elif 'interfaces' in old and 'interfaces' not in fresh:
            merged['interfaces'] = old['interfaces']
        return merged
    seen = set()
    for group in previous['nodes']:
        if not isinstance(group, dict):
            continue
        if group.get('id') == 'end_devices':
            hosts = group.setdefault('hosts', [])
            replacements = []
            for old in hosts:
                name = str(old.get('name') or '')
                key = entry_key(old)
                if key not in incoming and not old.get('observation_uid'):
                    candidates = [k for k, fresh in incoming.items() if fresh.get('name') == name and k not in seen]
                    if candidates:
                        key = candidates[0]
                        if key.startswith('uid:'):
                            old = {}  # A legacy name cannot prove this instance's config/MAC.
                if key in incoming and key not in seen:
                    replacements.append(merge_device(old, incoming[key]))
                    seen.add(key)
                elif not (inventory_complete and old.get('observation_uid')):
                    replacements.append(old)
            group['hosts'] = replacements
            continue
        name = entry_key(group)
        if name in incoming:
            replacement = merge_device(group, incoming[name])
            group.clear()
            group.update(replacement)
            seen.add(name)
    end_group = next((g for g in previous['nodes'] if isinstance(g, dict) and g.get('id') == 'end_devices'), None)
    for name, item in incoming.items():
        if name in seen:
            continue
        if item.get('type') == 'host':
            if end_group is None:
                end_group = {'id': 'end_devices', 'hosts': [], 'status': 'not_observed'}
                previous['nodes'].append(end_group)
            end_group.setdefault('hosts', []).append(item)
        else:
            previous['nodes'].append(item)
    metadata = previous.setdefault('metadata', {})
    metadata['collected_at_utc'] = utc()
    metadata['source'] = 'automatic_eve_cli_ssh_live_merge'
    atomic(path, previous)
    return True


def expire_payload(payload, now=None):
    """Used by the HTTP reader too, so a dead monitor cannot leave false green nodes."""
    now = time.time() if now is None else now
    data = copy.deepcopy(payload)
    monitor = data.setdefault('monitor', {})
    stale = now - monitor.get('last_power_epoch', 0) > monitor.get('stale_after', 20)
    heartbeat_stale = now - monitor.get('heartbeat_epoch', 0) > monitor.get('stale_after', 20)
    if monitor.get('enabled') and (stale or heartbeat_stale):
        monitor['state'] = 'stale'
        monitor['message'] = 'Dữ liệu giám sát hết hạn; kiểm tra kết nối EVE / tiến trình giám sát'
        for d in data.get('devices', []):
            d['status'] = 'unknown'
            d['power_status'] = 'unknown'
            d['status_reason'] = 'Dữ liệu trạng thái đã hết hạn'
            for p in d.get('interfaces', []):
                p['status'] = 'unknown'
    return data


class LiveMonitor:
    def __init__(self, root, adapter=None, settings=None):
        self.root = Path(root)
        file_settings = read_json(self.root / 'monitoring/live_settings.json')
        runtime_settings = settings or {}
        self.settings = {**DEFAULTS, **file_settings, **runtime_settings}
        # ``config_interval`` was the v7 name.  Keep it as a compatibility
        # alias while exposing the clearer full-round setting.
        if 'full_config_interval' not in runtime_settings and 'full_config_interval' not in file_settings:
            self.settings['full_config_interval'] = self.settings.get('config_interval', DEFAULTS['full_config_interval'])
        if os.getenv('NETTOPO_LIVE_ENABLED') is not None:
            self.settings['enabled'] = os.environ['NETTOPO_LIVE_ENABLED'].lower() not in ('0', 'false', 'no')
        for k in ('power_interval', 'status_interval', 'topology_interval', 'config_interval',
                  'full_config_interval', 'new_device_retry', 'new_device_window',
                  'stale_after', 'port_stale_after', 'probe_workers', 'config_workers',
                  'retry_after_error'):
            self.settings[k] = max(1, float(self.settings[k]))
        self.settings['auto_collect_loop'] = bool(self.settings.get('auto_collect_loop', True))
        self.adapter = adapter
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.diagnostics = create_diagnostics(self.root)
        self.inventory_wakeup = threading.Event()
        self.inventory_requested_uids = set()
        self.inventory = {}
        self.inventory_uids = set()
        self.records = {}
        self.removal_counts = {}
        self.pending_probes = set()
        self.pending_configs = set()
        self.config_requests = set()
        self.initialized = False
        self.last_power = 0
        self.power_uids = set()
        self.presence_uids = set()
        self.power_revision = 0
        self.topology_revision = 0
        self.last_inventory = 0
        self.power_error = ''
        self.topology_error = ''
        self.last_full_config = 0.0
        self.full_config_error = ''
        self.full_config_rounds = 0
        self.events = read_json(self.root / 'json/live_events.json', [])[-500:]
        self.known = set(read_json(self.root / 'json/live_known.json', []))
        # A restart continues an existing appearance; only an observed arrival
        # creates a new episode, including when EVE reuses a numeric node UID.
        self.saved_episodes = {d['uid']: d.get('observation_episode') for d in
                               read_json(self.root / 'json/live_state.json').get('devices', []) if d.get('uid')}
        self.actual_path = self.root / 'json' / str(self.settings.get('actual_json') or 'Auto_Collect.json')
        seed_document = read_json(self.actual_path)
        self.seed = {d['name']: d for d in flat(seed_document) if d.get('name')}
        self.seed_by_uid = {d['observation_uid']: d for d in flat(seed_document) if d.get('observation_uid')}
        self.seed_counts = {name: sum(d.get('name') == name for d in flat(seed_document)) for name in self.seed}
        self.seed_collected_at = (seed_document.get('metadata', {}).get('collected_at_utc')
                                  if seed_document.get('metadata', {}).get('source') != 'automatic_eve_cli_ssh_live_merge' else None)
        self.config_cache = read_json(self.root / 'json/live_configs.json')
        self.seed_stamp = None
        self.config_revision = 0
        self.observation_revision = 0
        self.evaluated_signature = None
        self.evaluated_revision = -1
        self.findings = None
        self.incident_view = None
        self.notifier = AlertNotifier(self.root)
        self.threads = []
        self.probes = ThreadPoolExecutor(max_workers=int(self.settings['probe_workers']), thread_name_prefix='status')
        self.configs = ThreadPoolExecutor(max_workers=int(self.settings['config_workers']), thread_name_prefix='config')
        self.auto_collector = None

    def event(self, kind, device, message, severity='info', **details):
        self.events.append({'event_id': uuid.uuid4().hex, 'event_type': kind, 'device': device,
                            'message': message, 'severity': severity, 'created_at_utc': utc(), 'state': 'EVENT', **details})
        self.events = self.events[-500:]
        atomic(self.root / 'json/live_events.json', self.events)

    def reconcile(self, inventory, now=None):
        now = time.time() if now is None else now
        with self.lock:
            existing_uids = set(self.inventory)
            first = not self.initialized
            previous_known = set(self.known)
            for uid, item in inventory.items():
                if uid not in self.records:
                    is_new = not first or (bool(previous_known) and uid not in previous_known)
                    # Seed by name only on the first attachment. Never inherit after ID/UUID replacement.
                    cached = self.config_cache.get(uid, {}) if not is_new else {}
                    seed = self._seed_for(uid, item['name']) if first and not is_new else {}
                    seed_at = seed.get('config_updated_at') or self.seed_collected_at
                    use_seed = bool(seed and seed_at and seed_at > (cached.get('updated_at') or ''))
                    seed = copy.deepcopy(seed if use_seed else (cached.get('config') or seed))
                    self.records[uid] = {'config': seed, 'config_status': 'saved' if seed else 'pending',
                        'config_updated_at': seed_at if use_seed else cached.get('updated_at'), 'born': now if is_new else 0,
                        'next_config': now if not seed else now + self.settings['full_config_interval'],
                        'power': item.get('power_status', 'unknown'), 'probe': {}, 'probe_at': 0,
                        'failures': 0, 'gateway_failures': 0, 'last_status': None, 'last_ports': {}}
                    self.records[uid].update(power_generation=0, recovery_pending=False, next_probe=0,
                                             probe_attempt_at=0, probe_error=None,
                                             observation_episode=uuid.uuid4().hex if is_new else self.saved_episodes.get(uid))
                    if is_new:
                        self.event('DEVICE_ADDED', item['name'], 'Phát hiện thiết bị mới trong lab EVE: ' + item['name'],
                                   baseline_check_pending=item.get('type') == 'host', device_uid=uid)
                elif self.inventory.get(uid, {}).get('name') not in (None, item['name']):
                    self.event('DEVICE_RENAMED', item['name'], 'Thiết bị đã đổi tên trên EVE')
                old_ports = self.inventory.get(uid, {}).get('interfaces')
                def signature(ports):
                    return [(p.get('name'), p.get('network_id'), p.get('connected_to'), p.get('peers')) for p in ports or []]
                if old_ports is not None and signature(old_ports) != signature(item.get('interfaces')):
                    self.event('LINKS_CHANGED', item['name'], 'Kết nối / cổng trên EVE đã thay đổi')
                    self.records[uid]['next_config'] = now
                    self.config_revision += 1
                self.removal_counts.pop(uid, None)
                self.inventory[uid] = item
                self.known.add(uid)
            # Require two COMPLETE successful inventories before deleting a node.
            # Include saved UIDs absent on startup, not only in-memory nodes.
            # Failed/partial inventories never call reconcile and cannot count.
            for uid in (existing_uids | previous_known) - set(inventory):
                self.removal_counts[uid] = self.removal_counts.get(uid, 0) + 1
                if self.removal_counts[uid] >= 2:
                    if uid in self.inventory:
                        self.event('DEVICE_REMOVED', self.inventory[uid]['name'], 'Thiết bị đã bị xóa khỏi lab EVE', device_uid=uid)
                    self.inventory.pop(uid, None)
                    self.records.pop(uid, None)
                    self.known.discard(uid)
                    self.saved_episodes.pop(uid, None)
                    self.config_cache.pop(uid, None)
                    self.removal_counts.pop(uid, None)
            self.initialized = True
            self.last_inventory = now
            self.inventory_uids = set(inventory)
            self.presence_uids = set(inventory)
            self.topology_revision += 1
            self.topology_error = ''
            # A power poll may have requested these while this inventory was
            # already being fetched. Its completed result satisfies the wakeup.
            self.inventory_requested_uids.difference_update(inventory)
            if not self.inventory_requested_uids:
                self.inventory_wakeup.clear()
            self.config_revision += 1 if first or existing_uids != set(self.inventory) or previous_known != self.known else 0
            atomic(self.root / 'json/live_known.json', sorted(self.known))
        if self.settings.get('merge_full_snapshot'):
            self._merge_current_snapshot()

    def _merge_current_snapshot(self):
        with self.lock:
            devices = [self._view(uid, time.time()) for uid in self.inventory]
        merge_full_snapshot(self.actual_path, devices, inventory_complete=True)

    def _seed_for(self, uid, name):
        if uid in self.seed_by_uid:
            return self.seed_by_uid[uid]
        candidate = self.seed.get(name, {})
        return candidate if self.seed_counts.get(name) == 1 and not candidate.get('observation_uid') else {}

    def apply_powers(self, powers, now=None):
        with self.lock:
            self.last_power = time.time() if now is None else now
            self.power_uids = set(powers)
            self.presence_uids = set(powers)
            self.power_revision += 1
            if self.power_error:
                self.event('SOURCE_RECOVERED', 'EVE-NG', 'Đã kết nối lại nguồn giám sát EVE')
            self.power_error = ''
            discovered = set(powers) - set(self.inventory)
            missing = set(self.inventory) - set(powers)
            if self.initialized and missing - self.inventory_requested_uids:
                self.inventory_requested_uids.update(missing)
                self.inventory_wakeup.set()
            if self.initialized and discovered - self.inventory_requested_uids:
                self.inventory_requested_uids.update(discovered)
                self.inventory_wakeup.set()
                self.diagnostics.info('[TOPO] Power observed %s new UID(s); requesting early inventory sync', len(discovered))
            for uid, record in self.records.items():
                previous = record['power']
                record['power'] = powers.get(uid, 'unknown')
                if record['power'] != previous:
                    record['power_generation'] = record.get('power_generation', 0) + 1
                    self.observation_revision += 1
                    record['probe'] = {}
                    record['probe_at'] = 0
                    record['failures'] = record['gateway_failures'] = 0
                    record['next_probe'] = 0
                    record['probe_attempt_at'] = 0
                    record['probe_error'] = None
                    record['recovery_pending'] = record['power'] == 'up'
                    if record['power'] == 'up':
                        record['next_config'] = time.time()

    def apply_probe(self, uid, result, now=None, generation=None):
        if result is None:
            return
        with self.lock:
            if uid not in self.records:
                return
            r = self.records[uid]
            if r['power'] != 'up' or (generation is not None and generation != r.get('power_generation', 0)):
                return  # a late probe cannot revive a powered-off node
            at = time.time() if now is None else now
            r['probe_attempt_at'] = at
            if result.get('reachable') is None and not result.get('ports'):
                previous_error = r.get('probe_error')
                r['probe_error'] = result.get('reason') or 'No usable port response'
                if r['probe_error'] != previous_error:
                    self.event('COLLECTION_FAILED', self.inventory[uid]['name'], r['probe_error'], 'warning', device_uid=uid, collection_kind='probe')
                r['next_probe'] = at + min(5, self.settings['status_interval'])
                return  # A failed attempt must not refresh the last valid observation.
            r['probe_error'] = None
            previous_ports = {port_key(p['name']): p for p in r['config'].get('interfaces', [])}
            previous_details = r['probe'].get('port_details') or {}
            changed = any('ip_address' in detail and
                (previous_details.get(name, previous_ports.get(port_key(name), {}))).get('ip_address') not in (None, detail['ip_address'])
                for name, detail in (result.get('port_details') or {}).items())
            old_host = r['probe'].get('host_addressing') or r['config']
            changed = changed or any(old_host.get(k) not in (None, value) for k, value in (result.get('host_addressing') or {}).items())
            if changed:
                self.config_requests.add(uid)
                r['next_config'] = 0
                self.diagnostics.info('[CONFIG] Probe observed addressing change; queued collection for UID %s', uid)
            r['probe'] = result
            r['probe_sequence'] = r.get('probe_sequence', 0) + 1
            self.observation_revision += 1
            r['probe_at'] = at
            r['next_probe'] = at + self.settings['status_interval']
            r['failures'] = r['failures'] + 1 if result.get('reachable') is False else 0
            gateway = result.get('gateway_probe', {}).get('status')
            r['gateway_failures'] = r['gateway_failures'] + 1 if gateway == 'unreachable' else 0

    def _view(self, uid, now):
        item, r = self.inventory[uid], self.records[uid]
        cfg = r['config']
        d = {**copy.deepcopy(cfg), **{k: copy.deepcopy(v) for k, v in item.items() if not k.startswith('_')}}
        probe = r['probe'] if now - r['probe_at'] <= self.settings['port_stale_after'] else {}
        power = r['power'] if now - self.last_power <= self.settings['stale_after'] else 'unknown'
        gateway = probe.get('gateway_probe', {})
        probe_seen = r['probe_at'] > 0
        try:
            captured = datetime.fromisoformat(str(r['config_updated_at']).replace('Z', '+00:00')).timestamp()
            config_stale = now - captured > max(60, self.settings['full_config_interval'] * 2)
        except (TypeError, ValueError):
            config_stale = True

        probe_ports = {
             port_key(name): str(value).strip().lower()
            for name, value in (probe.get('ports') or {}).items()
        }
        probe_details = {port_key(name): values for name, values in (probe.get('port_details') or {}).items()}
        # VPCS does not expose a useful interface/admin state through EVE's
        # node API.  EVE power is still authoritative for whether the VPC
        # node is running; the gateway ping adds reachability evidence.  A
        # missing/temporarily unreadable ping must not make a running VPC
        # look UNKNOWN or DOWN. Gateway failure is a separate connectivity
        # finding (NET-VPC-001), never evidence that EVE stopped the node.
        raw = item.get('_raw') or {}
        kind = ' '.join(str(raw.get(key) or '') for key in ('template', 'type', 'icon', 'image')).lower()
        is_vpc = 'vpc' in kind or str(item.get('name') or '').lower().startswith('vpc')
        if power == 'down':
            status, reason = 'down', 'Đã tắt trên EVE'
        elif power == 'unknown':
            status, reason = 'unknown', 'Chưa xác nhận trạng thái EVE'
        elif is_vpc:
            if gateway.get('status') == 'unreachable' and r['gateway_failures'] >= 2:
                status, reason = 'up', 'VPC đang chạy trên EVE; không liên lạc được gateway'
            elif gateway.get('status') == 'reachable':
                status, reason = 'up', 'Gateway phản hồi'
            else:
                status, reason = 'up', 'VPC đang chạy trên EVE; gateway chưa được xác nhận'
        else:
            # EVE power is the source of truth for router/switch/firewall/
            # server availability.  CLI probing is still used below for
            # individual port states and configuration, but is optional.
            status = 'up'
            reason = probe.get('reason') if probe.get('reachable') is True else 'Node đang chạy trên EVE'
        old = {port_key(p.get('name')): p for p in cfg.get('interfaces', [])}
        parents = {port_key(p['name']) for p in item.get('interfaces', [])}
        ports = []
        for p in item.get('interfaces', []):
            key = port_key(p['name'])
            merged = {**copy.deepcopy(old.get(key, {})), **copy.deepcopy(p)}
            # Topology carries no configuration IP; don't erase saved IP/VLAN data.
            for field in ('ip_address', 'subnet_mask', 'mac_address', 'device_interface'):
                if old.get(key, {}).get(field) is not None:
                    merged[field] = old[key][field]
            observed = probe_ports.get(key)
            details = probe_details.get(key, {})
            apply_port_evidence(merged, observed, details, config_stale=config_stale, power=power)
            if 'ip_address' in details:
                merged['ip_address'] = details['ip_address']
                merged['ipv4_observed_at'] = datetime.fromtimestamp(r['probe_at'], timezone.utc).isoformat()

            if observed not in ('up', 'down'):
                attached = (
                    p.get('network_id') is not None
                    or bool(p.get('connected_to'))
                    or bool(p.get('peers'))
                )

                if is_vpc and power == 'up' and attached:
                    if gateway.get('status') == 'unreachable' and r['gateway_failures'] >= 2:
                        observed = 'down'
                    else:
                        observed = 'up'
                elif probe_seen:
                    observed = 'unknown'
                else:
                    candidate = str(p.get('status') or '').lower()
                    observed = candidate if candidate in ('up', 'down') else 'unknown'

            merged['status'] = (
                'down' if power == 'down'
                else observed if power == 'up'
                else 'unknown'
            )
            for sub in merged.get('sub_interfaces', []):
                sub_key = port_key(key + '.' + str(sub.get('vlan_id')))
                sub_status = probe_ports.get(sub_key, 'unknown')

                sub['status'] = (
                    'down' if power == 'down'
                    else sub_status if power == 'up'
                    else 'unknown'
                )
                sub_details = probe_details.get(sub_key, {})
                apply_port_evidence(sub, sub_status, sub_details, config_stale=config_stale, power=power)
            ports.append(merged)
        for key, p in old.items():
            parent = port_key(p.get('parent_interface') or key.rsplit('.', 1)[0])
            if '.' in key and parent in parents:
                q = copy.deepcopy(p)
                q_key = port_key(p.get('device_interface') or key)
                apply_port_evidence(q, probe_ports.get(q_key), probe_details.get(q_key, {}),
                                    config_stale=config_stale, power=power)
                q['status'] = (
                    'down' if power == 'down'
                    else probe_ports.get(port_key(p.get('device_interface') or key), 'unknown')
                    if power == 'up'
                    else 'unknown'
                )
                ports.append(q)
        d.update(status=status, power_status=power, reachability=probe.get('reachable'), status_reason=reason,
                 observation_episode=r.get('observation_episode'),
                 interfaces=ports, config_status=r['config_status'], config_error=r.get('config_error'),
                 config_error_at=r.get('config_error_at'),
                 config_updated_at=r['config_updated_at'], new_device=bool(r['born'] and now-r['born'] < self.settings['new_device_window']),
                 live_last_checked= datetime.fromtimestamp(r['probe_at'], timezone.utc).isoformat() if r['probe_at'] else None)
        if probe.get('host_addressing'):
            d.update(probe['host_addressing'])
            d['host_address_observed_at'] = d['live_last_checked']
        d['presence_confirmed'] = uid in self.presence_uids and power != 'unknown'
        def evidence(at):
            return datetime.fromtimestamp(at, timezone.utc).isoformat() if at else None
        d['observation_evidence'] = {
            'power': evidence(self.last_power) if d['presence_confirmed'] and uid in self.power_uids else None,
            'topology': evidence(self.last_inventory) if not self.topology_error and d['presence_confirmed'] and uid in self.inventory_uids else None,
            'probe': evidence(r['probe_at']) if probe and not r.get('probe_error') and power == 'up' else None,
            'config': r['config_updated_at'] if not config_stale and power == 'up' and r['config_status'] not in ('waiting', 'failed') else None}
        revisions = {'power': self.power_revision, 'topology': self.topology_revision, 'probe': r.get('probe_sequence', 0), 'config': r['config_updated_at']}
        d['observation_ids'] = {source: str(uid) + '|' + source + '|' + str(revisions[source]) + '|' + str(at)
                                for source, at in d['observation_evidence'].items() if at}
        d['live_last_attempt'] = datetime.fromtimestamp(r['probe_attempt_at'], timezone.utc).isoformat() if r.get('probe_attempt_at') else None
        d['live_probe_error'] = r.get('probe_error')
        d['config_stale'] = config_stale
        if config_stale:
            d['collection_status'] = 'failed'
            d['collection_error'] = 'Saved configuration is stale or has no collection timestamp'
        if gateway:
            d['gateway_probe'] = {**gateway, 'consecutive_failures': r['gateway_failures']}
        return d

    def payload(self, now=None):
        now = time.time() if now is None else now
        with self.lock:
            devices = [self._view(uid, now) for uid in self.inventory]
            return expire_payload({'devices': devices, 'edges': edges_of(devices),
                'live_events': list(reversed(copy.deepcopy(self.events[-100:]))), 'live_findings': self.findings,
                'notification_feed': self.notifier.snapshot(),
                'monitor': {'enabled': bool(self.settings['enabled']), 'initialized': self.initialized,
                    'state': 'error' if self.power_error else 'live' if self.last_power else 'connecting',
                    'message': self.power_error or 'Giám sát trạng thái độc lập với cấu hình',
                    'topology_error': self.topology_error, 'last_power_epoch': self.last_power,
                    'heartbeat_epoch': now, 'stale_after': self.settings['stale_after'],
                    'display_timezone': self.settings.get('display_timezone', 'Asia/Ho_Chi_Minh'),
                    'last_update': datetime.fromtimestamp(self.last_power, timezone.utc).isoformat() if self.last_power else None,
                    'last_topology_update': datetime.fromtimestamp(self.last_inventory, timezone.utc).isoformat() if self.last_inventory else None,
                    'last_full_config_update': datetime.fromtimestamp(self.last_full_config, timezone.utc).isoformat() if self.last_full_config else None,
                    'full_config_error': self.full_config_error,
                    'full_config_rounds': self.full_config_rounds,
                    'power_interval': self.settings['power_interval'], 'status_interval': self.settings['status_interval'],
                    'topology_interval': self.settings['topology_interval'],
                    'full_config_interval': self.settings['full_config_interval'],
                    'auto_collect_loop': bool(self.settings.get('auto_collect_loop', True)),
                    'config_revision': self.config_revision, 'pending_configs': len(self.pending_configs), 'pending_probes': len(self.pending_probes)}}, now)

    @staticmethod
    def _status_file_key(uid):
        import re
        return re.sub(r'[^A-Za-z0-9_.-]+', '_', str(uid)).strip('_')[:180] or 'device'

    def _write_status_files(self, data):
        """Persist small per-device/per-port files for local consumers."""
        folder = self.root / 'json' / 'live_status'
        index = []
        updated = utc()
        for device in data.get('devices', []):
            key = self._status_file_key(device.get('uid') or device.get('name'))
            device_dir = folder / key
            summary = {k: device.get(k) for k in ('uid', 'id', 'name', 'type', 'status', 'power_status',
                                                   'reachability', 'status_reason', 'gateway_probe',
                                                   'new_device', 'live_last_checked')}
            summary['updated_at_utc'] = updated
            ports = {'uid': device.get('uid'), 'device': device.get('name'),
                     'updated_at_utc': updated,
                     'ports': [{'name': p.get('name'), 'status': p.get('status'),
                                'connected_to': p.get('connected_to'), 'network_id': p.get('network_id'),
                                'sub_interfaces': [{'name': s.get('name') or s.get('device_interface'),
                                                    'status': s.get('status'), 'vlan_id': s.get('vlan_id')}
                                                   for s in p.get('sub_interfaces', [])]}
                               for p in device.get('interfaces', [])]}
            atomic(device_dir / 'device.json', summary)
            atomic(device_dir / 'ports.json', ports)
            index.append({'uid': device.get('uid'), 'name': device.get('name'),
                          'status': device.get('status'), 'power_status': device.get('power_status'),
                          'device_file': str(Path('live_status') / key / 'device.json'),
                          'ports_file': str(Path('live_status') / key / 'ports.json')})
        atomic(folder / 'index.json', {'updated_at_utc': updated, 'devices': index})

    def request_config(self, uid):
        with self.lock:
            if uid not in self.records:
                raise KeyError('Thiết bị không còn trong lab')
            self.config_requests.add(uid)
            self.records[uid]['next_config'] = 0
            return {'status': 'queued', 'device': self.inventory[uid]['name']}

    def _probe_job(self, uid, item):
        started = time.monotonic()
        try:
            # Give the adapter both the EVE inventory and the last saved
            # per-device config.  VPCS may not print GATEWAY reliably on every
            # console, so the saved gateway is a safe probe target fallback.
            with self.lock:
                saved = copy.deepcopy(self.records.get(uid, {}).get('config') or {})
                generation = self.records.get(uid, {}).get('power_generation', 0)
            probe_item = {**copy.deepcopy(item), **saved}
            result = self.adapter.probe(probe_item)
            if result is None:
                with self.lock:
                    if uid in self.records:
                        self.records[uid]['next_probe'] = time.time() + .25
            else:
                self.apply_probe(uid, result, generation=generation)
                count = len(result.get('ports') or {})
                outcome = f'{count} ports read' if count else result.get('reason', 'No port response')
                print(f"[PORT] {datetime.now().astimezone().strftime('%H:%M:%S')} | {item['name']}: {outcome} | {time.monotonic()-started:.1f}s")
        finally:
            with self.lock:
                self.pending_probes.discard(uid)

    def _config_job(self, uid, item):
        try:
            if not self._collection_allowed(item):
                return
            result = self.adapter.collect_config(item)
            with self.lock:
                if self._collection_allowed(item):
                    r = self.records[uid]
                    r['config'] = result
                    r['config_status'] = 'ready'
                    r['config_error'] = None
                    r['config_error_at'] = None
                    r['config_updated_at'] = utc()
                    r['recovery_pending'] = False
                    self.config_revision += 1
                    self.config_cache[uid] = {'config': result, 'updated_at': r['config_updated_at']}
                    atomic(self.root / 'json/live_configs.json', self.config_cache)
                    if self.settings.get('merge_full_snapshot'):
                        self._merge_current_snapshot()
                    self.event('CONFIG_UPDATED', item['name'], 'Đã cập nhật cấu hình riêng thiết bị')
        except CollectionDeferred:
            with self.lock:
                if self._collection_allowed(item):
                    self.records[uid]['config_status'] = 'deferred'
        except Exception as exc:
            with self.lock:
                if self._collection_allowed(item):
                    r = self.records[uid]
                    r['config_status'] = 'waiting'
                    previous_error = r.get('config_error')
                    r['config_error'] = str(exc)[:180]
                    r['config_error_at'] = utc()
                    if r['config_error'] != previous_error:
                        self.event('COLLECTION_FAILED', item['name'], type(exc).__name__, 'warning', device_uid=uid, collection_kind='configuration')
        finally:
            with self.lock:
                self.pending_configs.discard(uid)
                if uid in self.records:
                    r = self.records[uid]
                    early = bool(r['born'] and time.time()-r['born'] < self.settings['new_device_window'])
                    same_generation = item.get('_power_generation', r.get('power_generation', 0)) == r.get('power_generation', 0)
                    if same_generation:
                        delay = 0 if r['config_status'] == 'deferred' else self.settings['retry_after_error'] if r['config_status'] == 'waiting' else self.settings['new_device_retry'] if early else self.settings['full_config_interval']
                        r['next_config'] = time.time() + delay
                    if uid in self.config_requests:
                        r['next_config'] = 0

    def _sync_seed(self):
        path = self.actual_path
        try:
            stamp = path.stat().st_mtime_ns
        except OSError:
            return
        if stamp == self.seed_stamp:
            return
        doc = read_json(path)
        if not doc.get('nodes'):
            return
        self.seed_stamp = stamp
        # This is our own projection of cached config + runtime, not a new
        # configuration collection. Reading it back revived old shutdown flags
        # and falsely advanced per-device collection times.
        if doc.get('metadata', {}).get('source') == 'automatic_eve_cli_ssh_live_merge':
            return
        updated = {d['name']: d for d in flat(doc) if d.get('name')}
        with self.lock:
            self.seed = updated
            self.seed_by_uid = {d['observation_uid']: d for d in flat(doc) if d.get('observation_uid')}
            self.seed_counts = {name: sum(d.get('name') == name for d in flat(doc)) for name in self.seed}
            self.seed_collected_at = doc.get('metadata', {}).get('collected_at_utc')
            for uid, item in self.inventory.items():
                r = self.records[uid]
                seed = self._seed_for(uid, item['name'])
                if seed and uid not in self.pending_configs and not r['born']:
                    # Only replace newer individual config with a provably newer full scan.
                    at = doc.get('metadata', {}).get('collected_at_utc', '')
                    if not r['config_updated_at'] or at > r['config_updated_at']:
                        r['config'] = copy.deepcopy(seed)
                        r['config_updated_at'] = at or None
                        r['config_status'] = 'saved'
                        self.config_revision += 1

    def _power_loop(self):
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                powers = self.adapter.powers()
                self.apply_powers(powers)
                print(f"[LIVE] {datetime.now().astimezone().strftime('%H:%M:%S')} | EVE status/power polled: {len(powers)} nodes | next in {self.settings['power_interval']}s")
            except Exception as exc:
                print(f"[LIVE][ERROR] {datetime.now().astimezone().strftime('%H:%M:%S')} | EVE status/power poll failed: {type(exc).__name__}: {exc}")
                with self.lock:
                    if not self.power_error:
                        self.event('SOURCE_LOST', 'EVE-NG', 'Không đọc được nguồn giám sát EVE; không kết luận thiết bị đã tắt', 'warning')
                    self.power_error = 'Không đọc được EVE: ' + type(exc).__name__ + ((': ' + str(exc)) if str(exc) else '')
            self.stop_event.wait(max(.1, self.settings['power_interval']-(time.monotonic()-started)))

    def _collection_allowed(self, device):
        with self.lock:
            record = self.records.get(device['uid'])
            return bool(record and record['power'] == 'up' and not self.stop_event.is_set()
                        and device.get('_power_generation', record.get('power_generation', 0)) == record.get('power_generation', 0))

    def _config_port_observation(self, device, result):
        self.apply_probe(device['uid'], result, generation=device.get('_power_generation'))

    def _should_yield_config(self, device):
        priority, now = device.get('_config_priority', 2), time.time()
        with self.lock:
            for uid, r in self.records.items():
                if uid == device['uid'] or r['power'] != 'up' or uid in self.pending_configs:
                    continue
                if r.get('next_config', 0) > now and uid not in self.config_requests:
                    continue
                new = bool(r.get('born') and now - r['born'] < self.settings['new_device_window'])
                other = 0 if r.get('recovery_pending') or uid in self.config_requests else 1 if new else 2
                if other < priority:
                    return True
        return False

    def _dispatch_probes(self):
        with self.lock:
            now = time.time()
            ordered = sorted(self.inventory, key=lambda uid: (
                0 if self.records[uid].get('recovery_pending') else
                2 if self.records[uid].get('born') and now - self.records[uid]['born'] < self.settings['new_device_window'] else 1,
                self.records[uid]['probe_at']))
            for uid in ordered:
                if len(self.pending_probes) >= int(self.settings['probe_workers']):
                    break
                r = self.records[uid]
                if r['power'] != 'up' or uid in self.pending_probes or now < r.get('next_probe', 0):
                    continue
                self.pending_probes.add(uid)
                self.probes.submit(self._probe_job, uid, copy.deepcopy(self.inventory[uid]))

    def _probe_loop(self):
        while not self.stop_event.is_set():
            try:
                self._dispatch_probes()
            except Exception as exc:
                logging.getLogger('toponetai.live').error('Probe scheduling failed: %s', type(exc).__name__)
            self.stop_event.wait(.25)

    def live_status(self):
        """Public status-loop entry point; uses the shared EVE adapter."""
        return self._power_loop()

    def _inventory_loop(self):
        next_regular = time.monotonic()
        while not self.stop_event.is_set():
            # One existing worker handles both periodic and requested scans.
            # A wakeup neither starts a new thread nor moves the regular deadline.
            self.inventory_wakeup.wait(max(0, next_regular - time.monotonic()))
            if self.stop_event.is_set():
                break
            with self.lock:
                requested = set(self.inventory_requested_uids)
                self.inventory_requested_uids.clear()
                self.inventory_wakeup.clear()
            started = time.monotonic()
            regular_due = started >= next_regular
            if not regular_due and not requested:
                continue
            if regular_due:
                next_regular = started + self.settings['topology_interval']
            try:
                self.reconcile(self.adapter.inventory())
                if requested:
                    self.diagnostics.info('[TOPO] Early inventory sync finished: %s nodes', len(self.inventory))
            except Exception as exc:
                with self.lock:
                    self.topology_error = 'Đồng bộ topology chưa thành công: ' + type(exc).__name__ + ((': ' + str(exc)) if str(exc) else '')
                # Do not immediately retry a failed wakeup. The next power poll
                # or regular inventory deadline can request another attempt.
                self.diagnostics.warning('[TOPO] Inventory sync failed: %s', type(exc).__name__)
            # A long scan also satisfies any regular deadline it ran through;
            # avoid back-to-back catch-up scans against the EVE API.
            while next_regular <= time.monotonic():
                next_regular += self.settings['topology_interval']

    def _record_transitions(self, data):
        """Emit each observed transition once, retaining the node's UID."""
        with self.lock:
            source_good = data['monitor']['state'] == 'live'
            for d in data['devices']:
                r = self.records[d['uid']]
                status = d['status']
                if r['last_status'] not in (None, status) and source_good:
                    self.event('DEVICE_' + status.upper(), d['name'], d['name'] + ': ' + str(d.get('status_reason') or status), 'warning' if status == 'down' else 'info', device_uid=d['uid'], mac_address=observed_mac(d))
                r['last_status'] = status
                for p in d['interfaces']:
                    key, value = p['name'], p['status']
                    old = r['last_ports'].get(key)
                    if old is not None and old != value and value in ('up', 'down') and source_good:
                        self.event('PORT_' + value.upper(), d['name'], f"{d['name']} {key}: {value.upper()}", 'warning' if value == 'down' else 'info', device_uid=d['uid'], interface=key, mac_address=observed_mac(d))
                    r['last_ports'][key] = value

    def _schedule_loop(self):
        """Persist runtime state and emit transitions once per second.

        Full configuration is scheduled by ``AutoCollector`` in
        ``_auto_collect_loop``. Keeping this loop focused on small JSON writes
        prevents a slow CLI/SSH collection from delaying status data.
        """
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                self._sync_seed()
                with self.lock:
                    data = self.payload()
                    self._record_transitions(data)
                try:
                    self.notifier.observe({**data, 'incidents': self.incident_view})
                    data['notification_feed'] = self.notifier.snapshot()
                except Exception as exc:
                    logging.getLogger('toponetai.notifications').error('Notification processing failed: %s', type(exc).__name__)
                atomic(self.root / 'json/live_state.json', data)
                self._write_status_files(data)
            except Exception as exc:
                # A malformed seed file or one failed status-file write must
                # never terminate the scheduler thread. The next tick keeps
                # the monitor alive and exposes the error to the UI.
                with self.lock:
                    self.topology_error = 'Vòng lặp giám sát gặp lỗi: ' + type(exc).__name__ + ((': ' + str(exc)) if str(exc) else '')
            self.stop_event.wait(max(.1, 1 - (time.monotonic() - started)))

    def _auto_collect_loop(self):
        """Run full configuration rounds without creating another EVE login."""
        from .auto_collect import AutoCollector

        collector = AutoCollector(self)
        self.auto_collector = collector
        next_full = 0.0
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                with self.lock:
                    ready = self.initialized and bool(self.inventory)
                if self.settings.get('auto_collect_loop', True) and ready:
                    now = time.time()
                    force_full = now >= next_full
                    if force_full or collector.has_urgent_work():
                        if force_full:
                            print(f"[CONFIG] {datetime.now().astimezone().strftime('%H:%M:%S')} | Starting full configuration collection")
                        summary = collector.auto_collect(force_full=force_full)
                        if force_full:
                            next_full = float('inf')
                        if summary['round_finished']:
                            with self.lock:
                                self.full_config_rounds += 1
                                self.last_full_config = time.time()
                                self.full_config_error = ''
                            next_full = time.time() + self.settings['full_config_interval']
                        if summary['requested'] or summary['round_finished']:
                            if summary['round_finished']:
                                totals = summary['round_counts']
                                print(f"[CONFIG] {datetime.now().astimezone().strftime('%H:%M:%S')} | Full collection finished: {totals['completed']}/{totals['requested']} devices, {totals['failed']} failed | next in {self.settings['full_config_interval']}s")
                            self.event('CONFIG_ROUND_COMPLETED', 'EVE-NG',
                                       f"Đã thu cấu hình {summary['completed']}/{summary['requested']} thiết bị"
                                       + (' (đợt đầy đủ kết thúc)' if summary['round_finished'] else ' (nhóm thiết bị)'),
                                       'warning' if summary['failed'] else 'info')
            except Exception as exc:
                print(f"[CONFIG][ERROR] {datetime.now().astimezone().strftime('%H:%M:%S')} | Full configuration collection failed: {type(exc).__name__}: {exc}")
                with self.lock:
                    self.full_config_error = f'{type(exc).__name__}: {exc}'
                    self.topology_error = 'Thu cấu hình tự động chưa thành công: ' + self.full_config_error
                # Do not tight-loop against EVE when a device/API is unavailable.
                next_full = time.time() + self.settings['retry_after_error']
            self.stop_event.wait(max(.5, min(2.0, 1 - (time.monotonic() - started))))

    def evaluate_once(self):
        """Evaluate new configuration/runtime evidence and advance live incidents."""
        from comparator.json_compare import compare_json
        from rules.rule_engine import NetworkRuleEngine
        from .database import IncidentDatabase
        from .incident_manager import apply_scan
        from .monitor import freshness, make_view
        from comparator.normalizer import node_id

        baseline_path = self.root / 'json/baseline.json'
        with self.lock:
            data = self.payload()
            devices = data['devices']
            # Runtime changes and expiry matter even when no full config round
            # has finished. Baseline edits must also trigger a new evaluation.
            states = [(d['name'], d.get('status'), [(p.get('name'), p.get('status'), p.get('admin_status'))
                       for p in d.get('interfaces', [])]) for d in devices]
            signature = (self.config_revision, self.observation_revision, self.power_revision, self.topology_revision,
                         baseline_path.stat().st_mtime_ns, repr(states), data['monitor']['state'])
            if not devices or signature == self.evaluated_signature:
                return None
            present = {node_id(d['name']) for d in devices}
            present_uids = {d['uid'] for d in devices}
            removed_hosts = []
            for incident in (self.incident_view or {}).get('incidents', []):
                if incident.get('rule_id') != 'NET-NODE-002' or incident.get('field') != 'host' or incident.get('state') == 'RESOLVED':
                    continue
                uid = incident.get('device_uid')
                if uid and uid not in present_uids and uid not in self.known or not uid and node_id(incident['device']) not in present:
                    removed_hosts.append(incident)
                elif not uid and any(d.get('type') == 'host' and d.get('uid') and node_id(d['name']) == node_id(incident['device']) for d in devices):
                    # Retain history while retiring the old aggregated name key.
                    removed_hosts.append({**incident, 'resolution_message': 'Đã chuyển cảnh báo cũ theo tên sang định danh UID của từng node'})
            if self.topology_error or data['monitor']['state'] != 'live':
                removed_hosts = []
        baseline = read_json(baseline_path)
        if not baseline.get('nodes'):
            raise ValueError('Baseline is missing or invalid; no incidents were changed')
        actual = manual_document(devices)
        engine = NetworkRuleEngine(self.root / 'rules/rules.json')
        result = engine.evaluate(
            baseline, actual, compare_json(baseline, actual),
            baseline_name=str(baseline_path), actual_name=str(self.root / 'json/live_actual.json'),
            removed_end_devices=removed_hosts)
        from .evidence import annotate_checks
        annotate_checks(result, {**data, 'incidents': self.incident_view or {}}, baseline, engine.defs)
        # A lifecycle database for live evidence is separate from the legacy
        # manual/offline incidents database. No old incidents are deleted.
        health = freshness(result)
        if data['monitor']['state'] != 'live':
            health.update(state='SOURCE_UNAVAILABLE', safe_to_process=False,
                          reason='Live source is stale or unavailable; incidents are not resolved')
        db_path = self.root / 'json/live_incidents.db'
        with IncidentDatabase(db_path) as db:
            changes = apply_scan(db, result) if health['safe_to_process'] else None
            view = make_view(db, health=health, result=changes, document=result,
                             db_path=db_path, input_path=self.root / 'json/live_findings.json')
        view['source'] = 'live'
        view['classification_version'] = 2
        atomic(self.root / 'json/live_actual.json', actual)
        atomic(self.root / 'json/live_findings.json', result)
        atomic(self.root / 'json/live_incidents.json', view)
        with self.lock:
            self.findings = result
            self.incident_view = view
            self.evaluated_revision = self.config_revision
            self.evaluated_signature = signature
        return view

    def _rules_loop(self):
        while not self.stop_event.is_set():
            try:
                self.evaluate_once()
            except Exception as exc:
                with self.lock:
                    self.topology_error = 'Kiểm tra cấu hình chưa thành công: ' + type(exc).__name__
            self.stop_event.wait(3)

    def start(self):
        if not self.settings['enabled']:
            return
        if self.adapter is None:
            from .live_eve import EveAdapter
            self.adapter = EveAdapter(self.settings, diagnostics=self.diagnostics)
        self.adapter.port_observer = self._config_port_observation
        self.adapter.collection_allowed = self._collection_allowed
        self.adapter.collection_yield = self._should_yield_config
        self.notifier.start()
        for fn in (self._inventory_loop, self.live_status, self._probe_loop, self._schedule_loop,
                   self._auto_collect_loop, self._rules_loop):
            t = threading.Thread(target=fn, name=fn.__name__, daemon=True)
            t.start()
            self.threads.append(t)

    def stop(self):
        self.stop_event.set()
        self.inventory_wakeup.set()
        self.notifier.stop()
        self.probes.shutdown(wait=False, cancel_futures=True)
        self.configs.shutdown(wait=False, cancel_futures=True)
        if self.adapter:
            self.adapter.close()
        close_diagnostics(self.diagnostics)
