"""One backend alert policy and feed shared by dashboard popups and Telegram."""
from __future__ import annotations
import copy
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import queue
import threading
import time
import uuid

from comparator.normalizer import node_id
from .telegram_notify import TelegramClient, notification_text

LOGGER = logging.getLogger('toponetai.notifications')
SEVERITIES = {'warning': 1, 'warn': 1, 'medium': 2, 'high': 3, 'error': 3, 'critical': 4, 'fatal': 4}
ROUTINE = {'CONFIG_UPDATED', 'CONFIG_ROUND_COMPLETED', 'DEVICE_ADDED', 'DEVICE_RENAMED', 'LINKS_CHANGED',
           'DEVICE_UP', 'PORT_UP', 'LINK_UP', 'SOURCE_RECOVERED', 'RESOLVED', 'RECOVERED', 'OBSERVED', 'ONGOING'}
IMPORTANT = {'DEVICE_DOWN', 'PORT_DOWN', 'LINK_DOWN', 'DEVICE_REMOVED', 'SOURCE_LOST'}
HEALTHY = {'PASS', 'OK', 'NORMAL', 'UP', 'RESOLVED', 'RECOVERED', 'INFO'}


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
        self.previous = {}
        self.last_notified = {}

    def update(self, snapshot, now=None):
        now = time.time() if now is None else now
        incidents = snapshot.get('incidents') or {}
        records = incidents.get('incidents') or []
        active = {}
        for record in records:
            if record.get('state') in ('NEW', 'ONGOING'):
                active[issue_key(record)] = (record, record.get('last_seen_utc') or timestamp(record), 'Detected')
        documents = [snapshot.get('live_findings') or {}, snapshot.get('findings') or {}]
        for document in documents:
            for record in document.get('findings') or []:
                active.setdefault(issue_key(record), (record, document.get('generated_at_utc') or timestamp(record), 'Evaluated'))
        candidates = []
        represented = set()
        events = [('live', record) for record in snapshot.get('live_events') or []]
        for event in incidents.get('recent_events') or []:
            if event.get('event_type') not in ('NEW', 'REOPENED', 'ESCALATED'):
                continue
            incident = next((r for r in records if r.get('incident_id') == event.get('incident_id')), {})
            if incident.get('state') == 'RESOLVED':
                continue
            detail = event.get('detail') or {}
            record = {**incident, **event, 'state': event['event_type'],
                      'severity': detail.get('severity') or detail.get('to') or incident.get('severity'),
                      'message': detail.get('message') or incident.get('message') or event['event_type']}
            events.append(('incident', record))
        for source, record in events:
            stamp = timestamp(record)
            identity = (source, record.get('event_id'), record.get('event_type'), stamp, issue_key(record))
            if identity in self.seen:
                continue
            self.seen[identity] = True
            if self.initialized and priority(record) and self.fresh(stamp, now):
                candidates.append((record, stamp, 'Detected', False))
                represented.add(issue_key(record))
        source_live = snapshot.get('monitor', {}).get('state') == 'live'
        safe = source_live and incidents.get('monitor', {}).get('safe_to_process') is not False
        for key, (record, confirmed, label) in active.items():
            rank = priority(record)
            if not rank:
                continue
            before = self.previous.get(key)
            if self.initialized and safe and key not in represented and (before is None or rank > before):
                stamp = (record.get('updated_at_utc') or confirmed) if before is not None else timestamp(record) or confirmed
                if self.fresh(stamp, now):
                    candidates.append((record, stamp, label, False))
                    represented.add(key)
            last = self.last_notified.setdefault(key, now)
            interval = 60 if rank >= 3 else 120
            at = epoch(confirmed)
            max_age = max(60, float(snapshot.get('monitor', {}).get('full_config_interval') or 180) * 2)
            if self.initialized and safe and key not in represented and now - last >= interval and at is not None and now - max_age <= at <= now + 5:
                candidates.append((record, confirmed, 'Last confirmed', True))
        notices = []
        for record, stamp, label, reminder in candidates:
            self.last_notified[issue_key(record)] = now
            notice = {'id': uuid.uuid4().hex, 'record': copy.deepcopy(record), 'timestamp': stamp,
                      'timeLabel': label, 'priority': priority(record),
                      'emitted_at_utc': datetime.fromtimestamp(now, timezone.utc).isoformat()}
            if reminder:
                notice['notificationKind'] = 'reminder'
            notices.append(notice)
        self.previous = {key: priority(record) for key, (record, _, _) in active.items()}
        self.last_notified = {key: at for key, at in self.last_notified.items() if key in active}
        self.initialized = True
        while len(self.seen) > 4000:
            del self.seen[next(iter(self.seen))]
        return sorted(notices, key=lambda n: (-n['priority'], n.get('notificationKind') == 'reminder', -(epoch(n['timestamp']) or 0)))

    def fresh(self, stamp, now):
        at = epoch(stamp)
        return at is not None and max(self.started_at, now - 60) <= at <= now + 5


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
            if self.stop_event.is_set() or emitted is None or time.time() - emitted > 60:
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
