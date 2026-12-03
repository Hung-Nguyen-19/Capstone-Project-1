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

from comparator.normalizer import node_id
from .telegram_notify import TelegramClient, notification_text

LOGGER = logging.getLogger('toponetai.notifications')
SEVERITIES = {'warning': 1, 'warn': 1, 'medium': 2, 'high': 3, 'error': 3, 'critical': 4, 'fatal': 4}
ROUTINE = {'CONFIG_UPDATED', 'CONFIG_ROUND_COMPLETED', 'DEVICE_RENAMED', 'LINKS_CHANGED',
           'DEVICE_UP', 'PORT_UP', 'LINK_UP', 'SOURCE_RECOVERED', 'RESOLVED', 'RECOVERED', 'OBSERVED', 'ONGOING', 'ESCALATED'}
IMPORTANT = {'DEVICE_DOWN', 'PORT_DOWN', 'LINK_DOWN', 'DEVICE_ADDED', 'DEVICE_REMOVED', 'SOURCE_LOST'}
HEALTHY = {'PASS', 'OK', 'NORMAL', 'UP', 'RESOLVED', 'RECOVERED', 'INFO'}
FRESH_SECONDS = 60
GROUP_SECONDS = 5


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
    return (record.get('rule_id') or '', node_id(record.get('device')), record.get('field') or '')


def timestamp(record):
    return next((record.get(k) for k in ('created_at_utc', 'event_at_utc', 'first_seen_utc', 'detected_at_utc') if epoch(record.get(k)) is not None), None)


class NotificationEngine:
    def __init__(self, started_at=None):
        self.started_at = int(time.time() if started_at is None else started_at)
        self.initialized = False
        self.seen = {}
        self.pending = {}
        self.recent_outages = {}

    def update(self, snapshot, now=None):
        now = time.time() if now is None else now
        incidents = snapshot.get('incidents') or {}
        records = incidents.get('incidents') or []
        by_id = {record.get('incident_id'): record for record in records}
        openings = incidents.get('new_events') if 'new_events' in incidents else incidents.get('recent_events') or []
        events = [('live', record) for record in snapshot.get('live_events') or []]
        for event in openings:
            if event.get('event_type') not in ('NEW', 'REOPENED'):
                continue
            incident = by_id.get(event.get('incident_id')) or {}
            if incident.get('state') == 'RESOLVED':
                continue
            detail = event.get('detail') or {}
            record = {**incident, **event, 'state': event['event_type'],
                      'severity': detail.get('severity') or detail.get('to') or incident.get('severity'),
                      'message': detail.get('message') or incident.get('message') or event['event_type']}
            events.append(('incident', record))
        monitor = snapshot.get('monitor') or {}
        live = not monitor or monitor.get('state') == 'live'
        safe = live and incidents.get('monitor', {}).get('safe_to_process') is not False
        devices = {node_id(d.get('name')): d for d in snapshot.get('devices') or []}
        self.recent_outages = {key: at for key, at in self.recent_outages.items() if now - at < FRESH_SECONDS}
        for source, record in events:
            stamp = record.get('event_at_utc') if source == 'incident' else timestamp(record)
            identity = (source, record.get('event_id'), record.get('event_type'), stamp, issue_key(record))
            if identity in self.seen:
                continue
            self.seen[identity] = True
            if not self.initialized or not priority(record) or not self.fresh(stamp, now):
                continue
            if source == 'incident' and not safe:
                continue
            if source == 'live' and not live and record.get('event_type') != 'SOURCE_LOST':
                continue
            key = node_id(record.get('device')) or 'network'
            node_down = str(devices.get(key, {}).get('status') or '').lower() == 'down'
            dependent = source == 'incident' and record.get('rule_id') in ('NET-NODE-003', 'NET-IF-001', 'NET-IF-004')
            if node_down and key in self.recent_outages and (record.get('event_type') == 'PORT_DOWN' or dependent):
                continue
            group = self.pending.setdefault(key, {'started': now, 'items': []})
            group['items'].append((record, stamp))
        notices = []
        for key, group in list(self.pending.items()):
            if now - group['started'] < GROUP_SECONDS:
                continue
            del self.pending[key]
            items = [(record, stamp) for record, stamp in group['items'] if self.fresh(stamp, now)]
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
                    match = re.search(r'interfaces\.([^.]+)\.', str(record.get('field') or ''))
                    if not match and record.get('event_type') == 'PORT_DOWN':
                        match = re.search(r'\b([\w/]+):\s*DOWN\b', str(record.get('message') or ''), re.I)
                    if match:
                        ports.add(match.group(1))
                if outage:
                    anchor['message'] = 'Thiết bị DOWN trên EVE' + (f'; {len(ports)} cổng liên quan' if ports else '')
                elif ports:
                    names = ', '.join(sorted(ports)[:4])
                    anchor['message'] = f'{len(ports)} cổng DOWN trên {anchor.get("device") or "thiết bị"}: {names}'
                else:
                    anchor['message'] = f'{len(items)} cảnh báo mới trên {anchor.get("device") or "thiết bị"}'
                anchor['related_alerts'] = [{'event_type': record.get('event_type'), 'rule_id': record.get('rule_id'),
                                             'field': record.get('field'), 'message': record.get('message'),
                                             'incident_id': record.get('incident_id'), 'timestamp': stamp}
                                            for record, stamp in items]
            if outage:
                self.recent_outages[key] = now
            stamp = min((stamp for _, stamp in items), key=lambda value: epoch(value) or 0)
            notices.append({'id': uuid.uuid4().hex, 'record': anchor, 'timestamp': stamp,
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
            notices = self.engine.update(snapshot)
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
