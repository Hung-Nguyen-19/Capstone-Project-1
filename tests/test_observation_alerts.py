"""Real rule/incident/notifier pipeline with a clock and mocked Telegram."""
import copy
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from monitoring.live_monitor import LiveMonitor, atomic
from monitoring.live_eve import EveAdapter
from monitoring.notifications import NotificationEngine, GROUP_SECONDS
from monitoring.evidence import select_evidence
from monitoring.database import IncidentDatabase

ROOT = Path(__file__).resolve().parents[1]
ROWS = 'Interface IP-Address OK? Method Status Protocol\nEthernet0/0 {} YES manual up up\n'


class ObservationAlertsTests(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())
        clock = patch('time.time', side_effect=lambda: self.now)
        clock.start(); self.addCleanup(clock.stop)
        for name in ('monitoring.live_monitor.utc', 'monitoring.incident_manager.stamp'):
            p = patch(name, side_effect=lambda: self.at(self.now))
            p.start(); self.addCleanup(p.stop)
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.baseline = {'metadata': {'collected_at_utc': self.at(self.now)}, 'nodes': [
            {'id': 'bo3', 'name': 'BO3', 'type': 'router', 'status': 'up', 'interfaces': [
                {'name': 'e0/0', 'ip_address': '10.100.16.1', 'subnet_mask': '255.255.255.128', 'status': 'up'}]}]}
        atomic(self.root/'json/baseline.json', self.baseline)
        atomic(self.root/'json/Auto_Collect.json', self.baseline)
        (self.root/'rules').mkdir()
        (self.root/'rules/rules.json').write_bytes((ROOT/'rules/rules.json').read_bytes())
        self.m = LiveMonitor(self.root, settings={'merge_full_snapshot': False, 'status_interval': 20, 'stale_after': 60, 'port_stale_after': 60})
        self.addCleanup(self.m.stop)
        self.inventory = {'r': {'uid': 'r', 'id': 'bo3', 'name': 'BO3', 'type': 'router', 'power_status': 'up',
            'interfaces': [{'name': 'e0/0', 'status': 'unknown'}]}}
        self.m.reconcile(self.inventory)
        self.m.apply_powers({'r': 'up'})
        self.m.apply_probe('r', EveAdapter.interface_observation(ROWS.format('10.100.16.1')))
        self.evaluate()
        self.m.notifier.client = Mock()
        self.m.notifier.client.status.return_value = {'enabled': True, 'configured': True}
        self.m.notifier.client.send_text.return_value = {'ok': True}
        self.observe()

    def at(self, value):
        return datetime.fromtimestamp(value, timezone.utc).isoformat()

    def evaluate(self):
        self.m._record_transitions(self.m.payload())
        self.m.evaluate_once()

    def observe(self):
        return self.m.notifier.observe({**self.m.payload(), 'incidents': self.m.incident_view})

    def flush(self):
        self.observe()
        self.now += GROUP_SECONDS + .1
        return self.observe()

    def ip(self, value):
        self.now += 20
        self.m.apply_powers({uid: r['power'] for uid, r in self.m.records.items()})
        self.m.apply_probe('r', EveAdapter.interface_observation(ROWS.format(value)))
        self.evaluate()

    def incident(self):
        return next(r for r in self.m.incident_view['incidents'] if r['rule_id'] == 'NET-IP-001')

    def test_ip_change_detects_before_config_and_only_new_probe_repeats(self):
        saved_at = self.m.records['r']['config_updated_at']
        self.ip('10.100.16.2')
        self.assertEqual((self.incident()['state'], self.incident()['actual']), ('NEW', '10.100.16.2'))
        self.assertEqual(self.m.records['r']['config_updated_at'], saved_at)
        self.assertIn('r', self.m.config_requests)
        self.assertIsNone(self.flush()[0].get('notificationKind'))
        self.m.observation_revision += 1  # Another device/rule can trigger evaluation.
        self.evaluate()
        self.assertEqual(self.incident()['occurrence_count'], 1)
        self.assertEqual(self.incident()['state'], 'NEW')
        self.assertEqual(self.flush(), [])
        self.ip('10.100.16.2')
        self.assertEqual((self.incident()['state'], self.incident()['occurrence_count']), ('ONGOING', 2))
        reminders = self.flush()
        self.assertEqual([n.get('notificationKind') for n in reminders], ['reminder'])
        self.assertEqual(reminders[0]['timestamp'], self.incident()['evidence_at_utc'])
        self.assertEqual(self.flush(), [])

    def test_deleted_ip_is_fail_but_probe_timeout_never_solves_it(self):
        self.ip('unassigned')
        self.assertEqual((self.incident()['actual'], self.incident()['state']), ('unassigned', 'NEW'))
        self.flush()
        self.now += 20
        self.m.apply_probe('r', {'reachable': None, 'ports': {}, 'reason': 'TimeoutError'})
        self.evaluate()
        self.assertNotEqual(self.incident()['state'], 'RESOLVED')
        self.assertEqual(self.flush(), [])
        self.assertEqual(self.m.notifier.snapshot(), [])
        self.ip('10.100.16.1')
        self.assertEqual(self.incident()['state'], 'RESOLVED')
        self.ip('10.100.16.2')
        self.assertEqual(self.incident()['state'], 'NEW')
        self.assertEqual(self.incident()['reopen_count'], 1)

    def test_queued_reminder_is_cancelled_after_confirmed_recovery(self):
        self.ip('10.100.16.2'); self.flush()
        # Empty the first notice without sending any real message.
        while not self.m.notifier.pending.empty(): self.m.notifier.pending.get_nowait()
        self.ip('10.100.16.2')
        reminders = self.flush()
        queued = self.m.notifier.pending.get_nowait()
        self.assertEqual(queued['id'], reminders[0]['id'])
        self.ip('10.100.16.1'); self.observe()
        self.m.notifier.deliver(queued)
        self.m.notifier.client.send_text.assert_not_called()
        self.assertEqual(self.m.notifier.snapshot(), [])

    def test_unknown_host_reminds_then_pauses_as_soon_as_power_uid_disappears(self):
        self.now += 20
        self.inventory['v'] = {'uid': 'v', 'id': 'v', 'name': 'VPC9', 'type': 'host', 'power_status': 'up', 'interfaces': []}
        self.m.reconcile(self.inventory)
        self.m.apply_powers({'r': 'up', 'v': 'up'}); self.evaluate()
        initial = self.flush()
        self.assertEqual(initial[0]['record']['severity'], 'high')
        self.now += 20
        self.m.apply_powers({'r': 'up', 'v': 'up'}); self.evaluate()
        reminders = self.flush()
        self.assertEqual([n.get('notificationKind') for n in reminders], ['reminder'])
        self.m.apply_powers({'r': 'up'})  # Inventory still retains the node.
        self.assertIn('v', self.m.inventory)
        self.assertTrue(self.m.inventory_wakeup.is_set())
        self.observe()
        self.assertFalse(any(n['record'].get('device_uid') == 'v' for n in self.m.notifier.snapshot()))
        self.m.notifier.deliver(reminders[0])
        self.m.notifier.client.send_text.assert_not_called()
        absent = {'r': self.inventory['r']}
        self.m.reconcile(absent); self.m.reconcile(absent); self.evaluate()
        incident = next(r for r in self.m.incident_view['incidents'] if r['rule_id'] == 'NET-NODE-002')
        self.assertEqual(incident['state'], 'RESOLVED')

    def test_config_only_rule_does_not_remind_from_probe_or_rule_timestamps(self):
        d = self.m.payload()['devices'][0]
        source, at, identity = select_evidence({'field': 'static_routes.0.0.0.0/0'}, d)
        r = {'incident_id': 'route', 'rule_id': 'NET-ROUTE-001', 'field': 'static_routes.0.0.0.0/0',
            'device': 'BO3', 'device_uid': 'r', 'severity': 'critical', 'state': 'ONGOING',
            'evidence_id': identity, 'evidence_at_utc': at, 'evidence_source': source}
        def snapshot():
            return {**self.m.payload(), 'incidents': {'incidents': [r], 'new_events': []}}
        e = NotificationEngine(self.now)
        e.update(snapshot(), self.now)
        self.now += 20
        self.m.apply_probe('r', EveAdapter.interface_observation(ROWS.format('10.100.16.1')))
        r['last_seen_utc'] = self.at(self.now)
        self.assertEqual(e.update(snapshot(), self.now), [])
        self.m.records['r']['config_updated_at'] = self.at(self.now)
        d = self.m.payload()['devices'][0]
        source, at, identity = select_evidence(r, d)
        r.update(evidence_id=identity, evidence_at_utc=at)
        e.update(snapshot(), self.now)
        self.assertEqual(len(e.update(snapshot(), self.now + GROUP_SECONDS)), 1)

    def test_port_high_reminds_on_fresh_probe_and_stops_on_up(self):
        down = EveAdapter.interface_observation(ROWS.format('10.100.16.1').replace('manual up up', 'manual administratively down down'))
        for i in range(2):
            self.now += 20
            self.m.apply_powers({'r': 'up'})
            self.m.apply_probe('r', down); self.evaluate()
            notices = self.flush()
            self.assertEqual(len(notices), 1)
            self.assertEqual(notices[0].get('notificationKind'), None if i == 0 else 'reminder')
        self.ip('10.100.16.1')
        self.assertEqual(self.flush(), [])
        self.assertFalse(any(r['state'] != 'RESOLVED' for r in self.m.incident_view['incidents'] if r['rule_id'] in ('NET-IF-001', 'NET-IF-003', 'NET-IF-004')))

    def test_stopped_unknown_host_and_source_loss_pause_reminders(self):
        self.now += 20
        self.inventory['v'] = {'uid': 'v', 'id': 'v', 'name': 'VPC9', 'type': 'host', 'power_status': 'up', 'interfaces': []}
        self.m.reconcile(self.inventory); self.m.apply_powers({'r': 'up', 'v': 'up'}); self.evaluate(); self.flush()
        self.now += 20
        self.m.apply_powers({'r': 'up', 'v': 'down'}); self.evaluate()
        notices = self.flush()
        self.assertFalse(any(n.get('notificationKind') == 'reminder' for n in notices))
        self.m.power_error = 'Session unavailable'
        self.observe()
        self.assertFalse(any(n.get('notificationKind') == 'reminder' for n in self.m.notifier.snapshot()))

    def test_duplicate_ip_uses_both_devices_observations_and_solves_when_unique(self):
        self.inventory['s'] = {**copy.deepcopy(self.inventory['r']), 'uid': 's', 'id': 'r2', 'name': 'R2'}
        self.m.reconcile(self.inventory); self.m.apply_powers({'r': 'up', 's': 'up'})
        self.m.apply_probe('s', EveAdapter.interface_observation(ROWS.format('10.100.16.2')))
        self.ip('10.100.16.2')
        duplicate = next(r for r in self.m.incident_view['incidents'] if r['rule_id'] == 'NET-IP-008')
        self.assertEqual((duplicate['state'], duplicate['evidence_source']), ('NEW', 'composite'))
        self.assertTrue(any(n['record'].get('rule_id') == 'NET-IP-008' for n in self.flush()))
        self.now += 20
        self.m.apply_powers({'r': 'up', 's': 'up'})
        for uid in ('r', 's'):
            self.m.apply_probe(uid, EveAdapter.interface_observation(ROWS.format('10.100.16.2')))
        self.evaluate()
        notices = self.flush()
        self.assertTrue(any(n['record'].get('rule_id') == 'NET-IP-008' and n.get('notificationKind') == 'reminder' for n in notices))
        self.now += 20
        self.m.apply_powers({'r': 'up', 's': 'up'})
        self.m.apply_probe('s', EveAdapter.interface_observation(ROWS.format('10.100.16.3')))
        self.evaluate()
        duplicate = next(r for r in self.m.incident_view['incidents'] if r['rule_id'] == 'NET-IP-008')
        self.assertEqual(duplicate['state'], 'RESOLVED')

    def test_additive_database_migration_preserves_incident_identity_and_history(self):
        self.ip('10.100.16.2')
        path = self.root/'json/live_incidents.db'
        with IncidentDatabase(path) as db:
            before = db.db.execute('SELECT incident_id,incident_key,state,occurrence_count FROM incidents').fetchall()
            events = db.db.execute('SELECT COUNT(*) FROM events').fetchone()[0]
            for column in ('evidence_id', 'evidence_at_utc', 'evidence_source', 'device_uid'):
                db.db.execute('ALTER TABLE incidents DROP COLUMN ' + column)
            db.db.commit()
        with IncidentDatabase(path) as db:
            after = db.db.execute('SELECT incident_id,incident_key,state,occurrence_count FROM incidents').fetchall()
            self.assertEqual([tuple(r) for r in before], [tuple(r) for r in after])
            self.assertEqual(db.db.execute('SELECT COUNT(*) FROM events').fetchone()[0], events)
            columns = {r[1] for r in db.db.execute('PRAGMA table_info(incidents)')}
            self.assertTrue({'evidence_id', 'evidence_at_utc', 'evidence_source', 'device_uid'} <= columns)

    def test_new_rule_timestamp_cannot_replay_old_configuration_evidence(self):
        d = self.m.payload()['devices'][0]
        d['observation_evidence']['config'] = self.at(self.now - 120)
        d['observation_ids']['config'] = 'old-config'
        record = {'incident_id': 'old', 'rule_id': 'NET-ROUTE-001', 'device': 'BO3', 'device_uid': 'r',
            'field': 'static_routes.0.0.0.0/0', 'state': 'NEW', 'severity': 'high',
            'evidence_id': 'old-config', 'evidence_source': 'config', 'evidence_at_utc': self.at(self.now - 120)}
        snapshot = {'monitor': {'state': 'live'}, 'devices': [d], 'incidents': {'incidents': [record],
            'new_events': [{'incident_id': 'old', 'event_id': 1, 'event_type': 'NEW', 'event_at_utc': self.at(self.now + 1)}]}}
        engine = NotificationEngine(self.now)
        engine.update({}, self.now)
        self.assertEqual(engine.update(snapshot, self.now + 1), [])
        self.assertEqual(engine.update(snapshot, self.now + 10), [])

    def test_legacy_baseline_mac_mismatch_requires_fresh_mac_not_power(self):
        self.baseline['nodes'].append({'id': 'end_devices', 'hosts': [
            {'name': 'Server_Farm', 'mac_address': 'c2:0c:0e:fa:00:00'}]})
        atomic(self.root/'json/baseline.json', self.baseline)
        self.inventory['s'] = {'uid': 's', 'id': 'server_farm', 'name': 'Server_Farm', 'type': 'host',
                               'power_status': 'up', 'interfaces': []}
        self.m.reconcile(self.inventory); self.m.apply_powers({'r': 'up', 's': 'up'})
        self.m.records['s'].update(config={'mac_address': 'c2:0c:10:38:00:00', 'mac_collection_status': 'observed'},
            config_status='waiting', config_updated_at=self.at(self.now - 86400))
        self.evaluate()
        check = next(r for r in self.m.findings['checks'] if r['rule_id'] == 'NET-NODE-002' and r['device'] == 'Server_Farm')
        self.assertEqual((check['status'], check['evidence_source']), ('INSUFFICIENT_DATA', 'config'))
        self.assertEqual(self.flush(), [])
        self.now += 20
        self.m.records['s'].update(config_status='ready', config_updated_at=self.at(self.now))
        self.m.config_revision += 1; self.evaluate()
        self.assertTrue(any(n['record'].get('device') == 'Server_Farm' for n in self.flush()))
        self.now += 20
        self.m.apply_powers({'r': 'up', 's': 'up'}); self.evaluate()
        self.assertEqual(self.flush(), [])

    def test_baseline_uid_match_does_not_call_same_node_an_intruder_for_mac_change(self):
        self.baseline['nodes'].append({'id': 'end_devices', 'hosts': [
            {'name': 'Server_Farm', 'observation_uid': 's', 'mac_address': 'c2:0c:0e:fa:00:00'}]})
        atomic(self.root/'json/baseline.json', self.baseline)
        self.inventory['s'] = {'uid': 's', 'id': 'server_farm', 'name': 'Server_Farm', 'type': 'host', 'power_status': 'up', 'interfaces': []}
        self.m.reconcile(self.inventory); self.m.apply_powers({'r': 'up', 's': 'up'})
        self.m.records['s'].update(config={'mac_address': 'c2:0c:10:38:00:00', 'mac_collection_status': 'observed'},
            config_status='ready', config_updated_at=self.at(self.now))
        self.evaluate()
        checks = [r for r in self.m.findings['checks'] if r['rule_id'] == 'NET-NODE-002' and r['device'] == 'Server_Farm']
        self.assertTrue(any(r['field'] == 'host' and r['status'] == 'PASS' for r in checks))
        self.assertTrue(any(r['field'] == 'host.mac_address' and r['status'] == 'NEEDS_REVIEW' for r in checks))


if __name__ == '__main__':
    unittest.main()
