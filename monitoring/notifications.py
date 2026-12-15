"""One backend alert policy and feed shared by dashboard popups and Telegram."""
from __future__ import annotations
import copy
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import queue
import re
import threading
import time
import uuid

from comparator.normalizer import node_id, interface_id, observed_mac
from .telegram_notify import TelegramClient, notification_text
from .evidence import notification_current, select_evidence

LOGGER = logging.getLogger('toponetai.notifications')
SEVERITIES = {'warning': 1, 'warn': 1, 'medium': 2, 'high': 3, 'error': 3, 'critical': 4, 'fatal': 4}
ROUTINE = {'CONFIG_UPDATED', 'CONFIG_ROUND_COMPLETED', 'COLLECTION_FAILED', 'DEVICE_RENAMED', 'LINKS_CHANGED',
           'DEVICE_UP', 'PORT_UP', 'LINK_UP', 'SOURCE_RECOVERED', 'RESOLVED', 'RECOVERED', 'OBSERVED', 'ONGOING', 'ESCALATED'}
IMPORTANT = {'DEVICE_DOWN', 'PORT_DOWN', 'LINK_DOWN', 'DEVICE_ADDED', 'DEVICE_REMOVED', 'SOURCE_LOST'}
HEALTHY = {'PASS', 'OK', 'NORMAL', 'UP', 'RESOLVED', 'RECOVERED', 'INFO'}
FRESH_SECONDS = 60
GROUP_SECONDS = 2


def epoch(value):
    try:
        date = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, TypeError):
        return None


def priority(record):
    kind = str(record.get('event_type') or '').strip().upper()
    state = str(record.get('state') or '').strip().upper()
    detail = record.get('detail') or {}
    status = str(record.get('status') or detail.get('status') or '').strip().upper()
    if kind == 'DEVICE_ADDED' and record.get('baseline_check_pending'):
        return 0  # The host's NET-NODE-002 NEW incident is the single push source.
    if kind in ROUTINE or state in HEALTHY or status in HEALTHY:
        return 0
    severity = str(record.get('severity') or detail.get('severity') or detail.get('to') or '').strip().lower()
    rank = SEVERITIES.get(severity, 0)
    if kind in IMPORTANT:
        return max(1, rank)
    if rank:
        return rank
    return int(not severity and (state in {'FAIL', 'FAILED', 'ERROR', 'DOWN'} or status in {'FAIL', 'FAILED', 'ERROR', 'DOWN'}))


def issue_key(record):
    return (record.get('rule_id') or '', device_key(record), record.get('field') or '')


def device_key(record):
    uid = record.get('device_uid') or record.get('uid')
    return 'uid:' + str(uid) if uid else 'name:' + node_id(record.get('device') or record.get('name'))


def port_key(record):
    if record.get('interface'):
        return interface_id(record['interface'])
    match = re.match(r'^interfaces\.(.+)\.(?:status|admin_status|oper_status|protocol_status|shutdown)$', str(record.get('field') or ''))
    if not match and record.get('event_type') in ('PORT_DOWN', 'PORT_UP'):
        match = re.search(r'\b([\w/.]+):\s*(?:DOWN|UP)\b', str(record.get('message') or ''), re.I)
    return interface_id(match.group(1)) if match else None


def timestamp(record):
    return next((record.get(k) for k in ('created_at_utc', 'event_at_utc', 'first_seen_utc', 'detected_at_utc') if epoch(record.get(k)) is not None), None)


class NotificationEngine:
    def __init__(self, started_at=None):
        self.started_at = round(time.time() if started_at is None else started_at, 6)
        self.initialized = False
        self.seen = {}
        self.pending = {}
        self.recent_outages = {}
        self.port_notices = {}
        self.last_evidence = {}

    def update(self, snapshot, now=None):
        now = time.time() if now is None else now
        incidents = snapshot.get('incidents') or {}
        records = incidents.get('incidents') or []
        by_id = {record.get('incident_id'): record for record in records}
        openings = incidents.get('new_events') if 'new_events' in incidents else incidents.get('recent_events') or []
        latest = {}
        for event in openings:
            if event.get('event_type') not in ('NEW', 'REOPENED'):
                continue
            key = event.get('incident_id') or ('event', event.get('event_id'), event.get('event_at_utc'))
            event_id = str(event.get('event_id') or '')
            order = (epoch(event.get('event_at_utc')) or 0, int(event_id) if event_id.isdigit() else 0)
            if key not in latest or order > latest[key][0]:
                latest[key] = (order, event)
        openings = [item[1] for item in latest.values()]
        if not self.initialized:
            self.last_evidence.update({r['incident_id']: r.get('evidence_id') for r in records if r.get('incident_id')})
        recoveries = [event for event in incidents.get('recent_events') or [] if event.get('event_type') == 'RESOLVED']
        events = [('live', record) for record in snapshot.get('live_events') or []]
        for event in [*openings, *recoveries]:
            if event.get('event_type') not in ('NEW', 'REOPENED', 'RESOLVED'):
                continue
            incident = by_id.get(event.get('incident_id')) or {}
            if incident.get('state') == 'RESOLVED' and event.get('event_type') != 'RESOLVED':
                if event.get('event_id') is not None:
                    self.seen[('incident', str(event['event_id']))] = True
                continue
            detail = event.get('detail') or {}
            record = {**incident, **event, 'state': event['event_type'],
                      'severity': detail.get('severity') or detail.get('to') or incident.get('severity'),
                      'message': detail.get('message') or incident.get('message') or event['event_type']}
            for field in ('device_uid', 'mac_address'):
                if detail.get(field):
                    record[field] = detail[field]
            events.append(('incident', record))
        pending_openings = {e.get('incident_id') for e in openings if ('incident', str(e.get('event_id'))) not in self.seen and self.fresh(e.get('event_at_utc'), now)}
        for record in records:
            evidence = record.get('evidence_id')
            if self.initialized and record.get('state') == 'ONGOING' and SEVERITIES.get(str(record.get('severity')).lower(), 0) >= 3 and \
                    evidence and evidence != self.last_evidence.get(record.get('incident_id')) and record.get('incident_id') not in pending_openings and \
                    self.fresh(record.get('evidence_at_utc'), now) and notification_current(record, snapshot, reminder=True):
                events.append(('reminder', {**record, 'event_type': 'REMINDER', 'event_id': str(record['incident_id']) + ':' + evidence,
                    'event_at_utc': record['evidence_at_utc'], 'notification_kind': 'reminder'}))
        monitor = snapshot.get('monitor') or {}
        live = not monitor or monitor.get('state') == 'live'
        safe = live and incidents.get('monitor', {}).get('safe_to_process') is not False
        devices, by_name = {}, {}
        for device in snapshot.get('devices') or []:
            devices[device_key(device)] = device
            by_name.setdefault(node_id(device.get('name')), []).append(device)
        enriched = []
        for source, record in events:
            record = dict(record)
            matches = by_name.get(node_id(record.get('device')), [])
            if not record.get('device_uid') and len(matches) == 1:
                record['device_uid'] = matches[0].get('uid')
            device = devices.get(device_key(record), {})
            if device.get('name'):
                record['device'] = device['name']
            if source == 'live' and 'observation_evidence' in device and record.get('event_type') in ('DEVICE_DOWN', 'PORT_DOWN'):
                field = 'status' if record['event_type'] == 'DEVICE_DOWN' else 'interfaces.' + str(record.get('interface')) + '.status'
                record.update(field=field, runtime_condition='device_down' if field == 'status' else 'port_down')
                evidence_source, evidence_at, evidence_id = select_evidence(record, device)
                record.update(evidence_source=evidence_source, evidence_at_utc=evidence_at, evidence_id=evidence_id)
            if not record.get('mac_address') and observed_mac(device):
                record['mac_address'] = observed_mac(device)
            enriched.append((source, record))
        # Apply recovery before the next failure even if feeds are newest-first.
        events = sorted(enriched, key=lambda pair: epoch(pair[1].get('event_at_utc') if pair[0] == 'incident' else timestamp(pair[1])) or 0)
        self.recent_outages = {key: at for key, at in self.recent_outages.items() if now - at < FRESH_SECONDS}
        self.port_notices = {key: at for key, at in self.port_notices.items() if now - at < FRESH_SECONDS}
        for source, record in events:
            stamp = record.get('event_at_utc') if source == 'incident' else timestamp(record)
            identity = (source, str(record['event_id'])) if record.get('event_id') is not None else (source, record.get('event_type'), stamp, issue_key(record))
            if identity in self.seen:
                continue
            if (not self.initialized and (epoch(stamp) or 0) <= self.started_at) or not self.fresh(stamp, now) or \
                    record.get('evidence_id') and not self.fresh(record.get('evidence_at_utc'), now):
                self.seen[identity] = True
                continue
            if source in ('incident', 'reminder') and not safe:
                continue
            if not notification_current(record, snapshot, reminder=source == 'reminder'):
                continue
            if source == 'live' and not live and record.get('event_type') != 'SOURCE_LOST':
                continue
            self.seen[identity] = True
            if record.get('evidence_id') and record.get('incident_id'):
                self.last_evidence[record['incident_id']] = record['evidence_id']
            key = device_key(record)
            port = port_key(record)
            if record.get('event_type') == 'DEVICE_UP':
                self.recent_outages.pop(key, None)
                self.port_notices = {issue: at for issue, at in self.port_notices.items() if issue[0] != key}
            elif record.get('event_type') in ('PORT_UP', 'RESOLVED') and port:
                self.port_notices.pop((key, port), None)
            if not priority(record):
                continue
            node_down = str(devices.get(key, {}).get('status') or '').lower() == 'down'
            dependent = source == 'incident' and record.get('rule_id') in ('NET-NODE-003', 'NET-IF-001', 'NET-IF-004')
            if node_down and key in self.recent_outages and (record.get('event_type') == 'PORT_DOWN' or dependent):
                continue
            # A rule's delayed confirmation and the runtime PORT_DOWN are one
            # episode. An observed UP/RESOLVED resets this, allowing re-failure.
            port_failure = port and (record.get('event_type') == 'PORT_DOWN' or
                source == 'incident' and record.get('rule_id') in ('NET-IF-001', 'NET-IF-003', 'NET-IF-004')
                and str(record.get('actual') or '').lower() in ('down', 'administratively down'))
            if port_failure and (key, port) in self.port_notices:
                continue
            group = self.pending.setdefault(key, {'started': now, 'items': []})
            group['items'].append((record, stamp))
        notices = []
        for key, group in list(self.pending.items()):
            if now - group['started'] < GROUP_SECONDS:
                continue
            del self.pending[key]
            items = [(record, stamp) for record, stamp in group['items'] if self.fresh(stamp, now) and
                     notification_current(record, snapshot, reminder=record.get('notification_kind') == 'reminder')]
            if not items:
                continue
            outage = next((record for record, _ in items if record.get('event_type') == 'DEVICE_DOWN'), None)
            anchor = copy.deepcopy(outage or max(items, key=lambda item: priority(item[0]))[0])
            rank = max(priority(record) for record, _ in items)
            strongest = next(record for record, _ in items if priority(record) == rank)
            anchor['severity'] = strongest.get('severity') or ('warning' if rank == 1 else 'high')
            if str(anchor['severity']).lower() in ('info', 'low', 'none'):
                anchor['severity'] = 'warning'
            if len(items) > 1:
                ports = set()
                for record, _ in items:
                    port = port_key(record)
                    if port:
                        ports.add(port)
                if outage:
                    anchor['message'] = 'Thiết bị DOWN trên EVE' + (f'; {len(ports)} cổng liên quan' if ports else '')
                elif ports and anchor.get('rule_id') != 'NET-VPC-001':
                    names = ', '.join(sorted(ports)[:4])
                    anchor['message'] = f'{len(ports)} cổng DOWN trên {anchor.get("device") or "thiết bị"}: {names}'
                elif not ports:
                    anchor['message'] = f'{len(items)} cảnh báo mới trên {anchor.get("device") or "thiết bị"}'
                anchor['related_alerts'] = [{'event_type': record.get('event_type'), 'rule_id': record.get('rule_id'),
                                             'field': record.get('field'), 'message': record.get('message'),
                                             'device_uid': record.get('device_uid'), 'evidence_id': record.get('evidence_id'),
                                             'evidence_source': record.get('evidence_source'), 'evidence_at_utc': record.get('evidence_at_utc'),
                                             'actual': record.get('actual'), 'severity': record.get('severity'), 'runtime_condition': record.get('runtime_condition'),
                                             'incident_id': record.get('incident_id'), 'timestamp': stamp}
                                            for record, stamp in items]
            if outage:
                self.recent_outages[key] = now
            for record, _ in items:
                port = port_key(record)
                if port and (record.get('event_type') == 'PORT_DOWN' or record.get('rule_id') in ('NET-IF-001', 'NET-IF-003', 'NET-IF-004') and str(record.get('actual') or '').lower() in ('down', 'administratively down')):
                    self.port_notices[(key, port)] = now
            stamp = min((stamp for _, stamp in items), key=lambda value: epoch(value) or 0)
            notices.append({'id': uuid.uuid4().hex, 'record': anchor, 'timestamp': stamp,
                            'notificationKind': 'reminder' if all(r.get('notification_kind') == 'reminder' for r, _ in items) else None,
                            'timeLabel': 'Detected', 'priority': rank,
                            'emitted_at_utc': datetime.fromtimestamp(now, timezone.utc).isoformat()})
        self.initialized = True
        while len(self.seen) > 4000:
            del self.seen[next(iter(self.seen))]
        return sorted(notices, key=lambda n: (-n['priority'], -(epoch(n['timestamp']) or 0)))

    def fresh(self, stamp, now):
        at = epoch(stamp)
        return at is not None and max(self.started_at, now - FRESH_SECONDS) <= at <= now + 5


class AlertNotifier:
    def __init__(self, root):
        self.root = Path(root)
        self.client = TelegramClient(root)
        self.engine = NotificationEngine()
        self.lock = threading.Lock()
        self.feed = []
        self.pending = queue.Queue(maxsize=200)
        self.stop_event = threading.Event()
        self.thread = None
        self.delivery = {'last_success_at': None, 'last_error': None, 'sent_count': 0}
        self.latest_snapshot = {}

    def start(self):
        if self.thread is None:
            self.thread = threading.Thread(target=self._worker, name='telegram-alerts', daemon=True)
            self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=1)

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.feed)

    def status(self):
        with self.lock:
            return {**self.client.status(), **self.delivery, 'pending': self.pending.qsize()}

    def observe(self, snapshot):
        with self.lock:
            self.latest_snapshot = snapshot
            notices = self.engine.update(snapshot)
            self.feed = [n for n in self.feed if notification_current(n['record'], snapshot, reminder=n.get('notificationKind') == 'reminder')]
            if notices:
                self.feed = (notices + self.feed)[:100]
        configured = self.client.status()
        if configured['enabled'] and configured['configured']:
            for notice in notices:
                try:
                    self.pending.put_nowait(notice)
                except queue.Full:
                    LOGGER.warning('Telegram queue full; skipped an alert instead of delaying live monitoring')
        return notices

    def deliver(self, notice):
        for attempt in range(3):
            with self.lock:
                if not notification_current(notice['record'], self.latest_snapshot, reminder=notice.get('notificationKind') == 'reminder'):
                    return
            emitted = epoch(notice.get('emitted_at_utc'))
            detected = epoch(notice.get('timestamp'))
            if self.stop_event.is_set() or emitted is None or detected is None or \
                    time.time() - emitted > FRESH_SECONDS or time.time() - detected > FRESH_SECONDS:
                return
            result = self.client.send_text(notification_text(notice))
            with self.lock:
                if result['ok']:
                    self.delivery.update(last_success_at=datetime.now(timezone.utc).isoformat(), last_error=None,
                                         sent_count=self.delivery['sent_count'] + 1)
                else:
                    self.delivery['last_error'] = result['error']
            if result['ok']:
                return
            LOGGER.warning('Telegram delivery failed: %s', result['error'])
            if not result.get('retryable') or attempt == 2:
                return
            if self.stop_event.wait(result.get('retry_after', 2 ** (attempt + 1))):
                return

    def _worker(self):
        while not self.stop_event.is_set():
            try:
                notice = self.pending.get(timeout=.5)
            except queue.Empty:
                continue
            try:
                self.deliver(notice)
            except Exception as exc:
                # Never log request URLs: Telegram's token is part of the URL.
                LOGGER.error('Telegram worker failed: %s', type(exc).__name__)
            finally:
                self.pending.task_done()
