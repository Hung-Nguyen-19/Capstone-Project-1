"""Telegram and shared popup policy tests; all Telegram HTTP is mocked."""
import copy
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
import urllib.error
from unittest.mock import Mock, patch

from monitoring.notifications import AlertNotifier, NotificationEngine, priority
from monitoring.telegram_notify import TelegramClient, notification_text

START = 1_800_000_000
TOKEN = '123456789:' + 'x' * 32


def at(seconds):
    return datetime.fromtimestamp(START + seconds, timezone.utc).isoformat()


def event(identity, seconds=1, kind='DEVICE_DOWN', severity='warning'):
    return {'event_id': identity, 'event_type': kind, 'created_at_utc': at(seconds),
            'state': 'EVENT', 'device': 'R1', 'severity': severity, 'message': 'R1 down'}


def state(seconds=0, severity='high', current='ONGOING', live=True):
    record = {'incident_id': 'inc1', 'rule_id': 'NET-IF-004', 'device': 'bo1',
              'field': 'interfaces.e0/0.admin_status', 'state': current,
              'severity': severity, 'message': 'Port shut down', 'occurrence_count': 2,
              'first_seen_utc': at(1), 'last_seen_utc': at(seconds)}
    return {'monitor': {'state': 'live' if live else 'stale', 'full_config_interval': 180},
            'incidents': {'monitor': {'safe_to_process': live}, 'incidents': [record]}, 'live_events': []}


class NotificationPolicyTests(unittest.TestCase):
    def test_outages_notify_but_routine_and_resolved_records_stay_silent(self):
        for kind in ('DEVICE_DOWN', 'PORT_DOWN', 'SOURCE_LOST', 'DEVICE_REMOVED'):
            self.assertGreater(priority(event(kind, kind=kind)), 0)
        for kind in ('CONFIG_UPDATED', 'CONFIG_ROUND_COMPLETED', 'DEVICE_UP', 'PORT_UP', 'SOURCE_RECOVERED', 'RESOLVED'):
            self.assertEqual(priority(event(kind, kind=kind, severity='high')), 0)
        for severity in ('info', 'low', 'none'):
            self.assertEqual(priority({'state': 'NEW', 'severity': severity}), 0)

    def test_first_snapshot_is_silent_and_only_new_event_ids_notify_once(self):
        engine = NotificationEngine(START)
        self.assertEqual(engine.update({'live_events': [event('existing', 0)]}, START), [])
        data = {'live_events': [event('new'), event('existing', 0)]}
        notices = engine.update(data, START + 1)
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]['record']['event_id'], 'new')
        self.assertEqual(engine.update(data, START + 2), [])

    def test_old_history_and_reconnect_backlogs_do_not_notify(self):
        engine = NotificationEngine(START)
        engine.update({}, START)
        self.assertEqual(engine.update({'live_events': [event('old', -1), event('late', 1)]}, START + 120), [])
        self.assertEqual(len(engine.update({'live_events': [event('new', 121)]}, START + 121)), 1)

    def test_shared_engine_reminds_high_at_60_and_medium_at_120_seconds(self):
        for severity, interval in (('high', 60), ('critical', 60), ('warning', 120), ('medium', 120)):
            engine = NotificationEngine(START)
            engine.update(state(0, severity), START)
            self.assertEqual(engine.update(state(interval - 1, severity), START + interval - 1), [])
            notices = engine.update(state(interval, severity), START + interval)
            self.assertEqual(len(notices), 1)
            self.assertEqual(notices[0]['notificationKind'], 'reminder')
            self.assertEqual(notices[0]['timestamp'], at(interval))

    def test_new_incident_and_its_event_and_finding_generate_one_notification(self):
        engine = NotificationEngine(START)
        engine.update({}, START)
        data = state(1, current='NEW')
        record = data['incidents']['incidents'][0]
        data['incidents']['recent_events'] = [{**record, 'event_id': 1, 'event_type': 'NEW', 'event_at_utc': at(1)}]
        data['live_findings'] = {'generated_at_utc': at(1), 'findings': [{**record, 'state': 'FINDING'}]}
        self.assertEqual(len(engine.update(data, START + 1)), 1)

    def test_findings_escalate_without_repeating_every_evaluation(self):
        engine = NotificationEngine(START)
        engine.update({}, START)
        def data(seconds, severity):
            return {'monitor': {'state': 'live'}, 'live_findings': {'generated_at_utc': at(seconds),
                    'findings': [{'rule_id': 'R', 'device': 'IT', 'field': 'ip', 'severity': severity, 'status': 'FAIL'}]}}
        self.assertEqual(engine.update(data(1, 'low'), START + 1), [])
        self.assertEqual(len(engine.update(data(2, 'high'), START + 2)), 1)
        self.assertEqual(engine.update(data(3, 'high'), START + 3), [])

    def test_no_reminders_after_resolution_source_loss_or_expired_evidence(self):
        for data in (state(60, current='RESOLVED'), state(60, live=False), state(-1000)):
            engine = NotificationEngine(START)
            engine.update(state(), START)
            self.assertEqual(engine.update(data, START + 60), [])

    def test_source_lost_event_still_notifies_when_source_is_unavailable(self):
        engine = NotificationEngine(START)
        engine.update({}, START)
        data = {'monitor': {'state': 'error'}, 'live_events': [event('source', kind='SOURCE_LOST')]}
        self.assertEqual(len(engine.update(data, START + 1)), 1)

    def test_a_resolved_incident_does_not_replay_its_recent_new_event(self):
        engine = NotificationEngine(START)
        engine.update({}, START)
        data = state(2, current='RESOLVED')
        data['incidents']['recent_events'] = [{'event_id': 1, 'incident_id': 'inc1', 'event_type': 'NEW', 'event_at_utc': at(1)}]
        self.assertEqual(engine.update(data, START + 2), [])


class TelegramDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / '.env').write_text('TELEGRAM_ENABLED=true\nTELEGRAM_BOT_TOKEN=' + TOKEN + '\nTELEGRAM_CHAT_ID=123456\n')
        self.env = patch.dict(os.environ, {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def notice(self, seconds=None):
        stamp = datetime.fromtimestamp(time.time() if seconds is None else seconds, timezone.utc).isoformat()
        return {'id': 'notice1', 'record': state()['incidents']['incidents'][0], 'timestamp': stamp,
                'emitted_at_utc': stamp, 'timeLabel': 'Detected'}

    def test_http_request_uses_configured_chat_and_plain_text(self):
        client = TelegramClient(self.root)
        response = io.BytesIO(b'{"ok":true,"result":{"message_id":42}}')
        with patch('urllib.request.urlopen', return_value=response) as request:
            result = client.send_text('Important alert')
        req = request.call_args.args[0]
        payload = json.loads(req.data)
        self.assertEqual(payload['chat_id'], '123456')
        self.assertEqual(payload['text'], 'Important alert')
        self.assertNotIn('parse_mode', payload)
        self.assertTrue(result['ok'])

    def test_tokens_never_appear_in_returned_http_errors(self):
        error = urllib.error.HTTPError('https://api.telegram.org/bot' + TOKEN + '/sendMessage', 403, 'Forbidden', {},
            io.BytesIO(json.dumps({'description': 'Forbidden ' + TOKEN}).encode()))
        with patch('urllib.request.urlopen', side_effect=error):
            result = TelegramClient(self.root).send_text('test')
        self.assertFalse(result['ok'])
        self.assertFalse(result['retryable'])
        self.assertNotIn(TOKEN, json.dumps(result))

    def test_rate_limit_exposes_retry_after_and_missing_credentials_send_nothing(self):
        error = urllib.error.HTTPError('https://api.telegram.org', 429, 'Too Many Requests', {},
            io.BytesIO(b'{"description":"Too many requests","parameters":{"retry_after":5}}'))
        with patch('urllib.request.urlopen', side_effect=error):
            result = TelegramClient(self.root).send_text('test')
        self.assertEqual(result['retry_after'], 5)
        self.assertTrue(result['retryable'])
        (self.root / '.env').write_text('TELEGRAM_BOT_TOKEN=\nTELEGRAM_CHAT_ID=\n')
        with patch('urllib.request.urlopen') as request:
            self.assertFalse(TelegramClient(self.root).send_text('test')['ok'])
        request.assert_not_called()

    def test_background_delivery_does_not_require_a_browser(self):
        notifier = AlertNotifier(self.root)
        self.addCleanup(notifier.stop)
        notifier.client.send_text = Mock(return_value={'ok': True})
        notifier.start()
        notifier.pending.put(self.notice())
        deadline = time.time() + 2
        while notifier.pending.unfinished_tasks and time.time() < deadline:
            time.sleep(.01)
        notifier.client.send_text.assert_called_once()
        self.assertEqual(notifier.status()['sent_count'], 1)

    def test_expired_queued_alert_is_not_sent_as_new(self):
        notifier = AlertNotifier(self.root)
        notifier.client.send_text = Mock()
        notifier.deliver(self.notice(time.time() - 61))
        notifier.client.send_text.assert_not_called()

    def test_popup_feed_is_generated_even_when_telegram_has_not_been_configured(self):
        (self.root / '.env').write_text('TELEGRAM_BOT_TOKEN=\nTELEGRAM_CHAT_ID=\n')
        notifier = AlertNotifier(self.root)
        start = time.time()
        notifier.observe({})
        record = event('new')
        record['created_at_utc'] = datetime.fromtimestamp(start, timezone.utc).isoformat()
        notifier.observe({'live_events': [record]})
        self.assertEqual(len(notifier.snapshot()), 1)
        self.assertEqual(notifier.pending.qsize(), 0)

    def test_messages_include_severity_incident_and_vietnam_time(self):
        notice = self.notice(START)
        notice['notificationKind'] = 'reminder'
        text = notification_text(notice)
        self.assertIn('NHẮC LẠI', text)
        self.assertIn('HIGH', text)
        self.assertIn('inc1', text)
        self.assertIn('UTC+7', text)
        self.assertNotIn(TOKEN, text)


if __name__ == '__main__':
    unittest.main()
