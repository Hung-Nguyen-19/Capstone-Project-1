"""Repeated demo cycles and duplicate-name nodes; Telegram is always mocked."""
import copy
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from comparator.normalizer import to_network_model
from monitoring.live_monitor import LiveMonitor, atomic, manual_document, merge_full_snapshot, utc
from monitoring.notifications import NotificationEngine, GROUP_SECONDS
from monitoring.database import IncidentDatabase
from monitoring.incident_manager import apply_scan
from monitoring.monitor import make_view
from rules.rule_engine import NetworkRuleEngine
import nettopoai_auto_collect_json_main as collector

ROOT = Path(__file__).resolve().parents[1]


class LiveRecurrenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.baseline = {'metadata': {'collected_at_utc': utc()}, 'nodes': [
            {'id': 'r1', 'name': 'R1', 'type': 'router', 'status': 'up',
             'interfaces': [{'name': 'e0/0', 'status': 'up', 'protocol_status': 'up'}]}]}
        atomic(self.root/'json/baseline.json', self.baseline)
        atomic(self.root/'json/Auto_Collect.json', self.baseline)
        (self.root/'rules').mkdir()
        (self.root/'rules/rules.json').write_bytes((ROOT/'rules/rules.json').read_bytes())
        self.m = LiveMonitor(self.root, settings={'merge_full_snapshot': False})
        self.addCleanup(self.m.stop)
        self.r = {'uid': 'lab:r', 'id': 'r1', 'name': 'R1', 'type': 'router', 'power_status': 'up',
                  'interfaces': [{'name': 'e0/0', 'status': 'unknown'}]}
        self.inventory = {'lab:r': self.r}
        self.m.reconcile(self.inventory)
        self.m.apply_powers({'lab:r': 'up'})
        self.m.apply_probe('lab:r', {'reachable': True, 'ports': {'e0/0': 'up'}})
        self.m._record_transitions(self.m.payload())
        self.m.evaluate_once()
        self.clock = time.time()
        self.m.notifier.client = Mock()
        self.m.notifier.client.status.return_value = {'enabled': True, 'configured': True}
        self.m.notifier.client.send_text.return_value = {'ok': True}
        self.m.notifier.observe({**self.m.payload(), 'incidents': self.m.incident_view})

    def evaluate(self):
        self.m._record_transitions(self.m.payload())
        self.m.evaluate_once()

    def push(self):
        data = {**self.m.payload(), 'incidents': self.m.incident_view}
        self.clock += 1
        with patch('monitoring.notifications.time.time', return_value=self.clock):
            self.m.notifier.observe(data)
        self.clock += GROUP_SECONDS + .1
        with patch('monitoring.notifications.time.time', return_value=self.clock):
            notices = self.m.notifier.observe(data)
        while not self.m.notifier.pending.empty():
            self.m.notifier.deliver(self.m.notifier.pending.get_nowait())
        return notices

    def host(self, uid, mac=None):
        row = {'uid': uid, 'id': 'vpc', 'name': 'VPC', 'type': 'host', 'power_status': 'up', 'interfaces': []}
        if mac:
            row.update(mac_address=mac, mac_collection_status='observed')
        return row

    def add_host(self, uid):
        self.inventory[uid] = self.host(uid)
        self.m.reconcile(self.inventory)
        self.m.apply_powers({k: r['power'] for k, r in self.m.records.items()})
        self.evaluate()

    def test_two_same_name_hosts_each_push_once_even_with_identical_mac(self):
        self.add_host('lab:18')
        first = self.push()
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]['record']['device_uid'], 'lab:18')
        self.add_host('lab:19')
        second = self.push()
        detections = [n for n in second if n.get('notificationKind') != 'reminder']
        self.assertEqual(len(detections), 1)
        self.assertEqual(detections[0]['record']['device_uid'], 'lab:19')
        self.assertEqual([n['record']['device_uid'] for n in second if n.get('notificationKind') == 'reminder'], ['lab:18'])
        incidents = [r for r in self.m.incident_view['incidents'] if r['rule_id'] == 'NET-NODE-002']
        self.assertEqual(len({r['incident_id'] for r in incidents}), 2)
        for uid in ('lab:18', 'lab:19'):
            self.m.records[uid]['config'].update(mac_address='00:50:79:66:68:01', mac_collection_status='observed')
        self.m.config_revision += 1
        self.evaluate()
        self.assertEqual(self.push(), [])
        incidents = [r for r in self.m.incident_view['incidents'] if r['rule_id'] == 'NET-NODE-002']
        self.assertEqual(len({r['device_uid'] for r in incidents}), 2)
        self.assertTrue(all(r['mac_address'] == '00:50:79:66:68:01' for r in incidents))
        self.assertEqual(self.m.notifier.client.send_text.call_count, 3)

    def test_power_wakeup_detects_unstarted_vpc_and_routes_one_notice_to_both_channels(self):
        uid = 'lab:18'
        new_inventory = {**self.inventory, uid: {**self.host(uid), 'power_status': 'down'}}
        self.m.adapter = Mock()
        self.m.adapter.inventory.side_effect = [copy.deepcopy(self.inventory), copy.deepcopy(new_inventory)]
        clock, waits = [0], []
        def wait(timeout):
            waits.append(timeout)
            if len(waits) == 1:
                return False
            if len(waits) == 2:
                clock[0] = 20
                self.m.apply_powers({'lab:r': 'up', uid: 'down'})
                return True
            self.m.stop_event.set()
            return True
        with patch('monitoring.live_monitor.time.monotonic', side_effect=lambda: clock[0]), \
                patch.object(self.m.inventory_wakeup, 'wait', side_effect=wait):
            self.m._inventory_loop()
        self.m.stop_event.clear()
        self.assertEqual(waits[:2], [0, 30])
        self.assertEqual(self.m.adapter.inventory.call_count, 2)
        self.assertIn(uid, self.m.inventory)
        self.m.adapter.collect_config.assert_not_called()
        self.evaluate()
        notices = self.push()
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]['record']['rule_id'], 'NET-NODE-002')
        self.assertEqual(notices[0]['record']['device_uid'], uid)
        self.assertEqual(self.m.notifier.snapshot()[0]['id'], notices[0]['id'])  # Dashboard feed.
        self.m.notifier.client.send_text.assert_called_once()  # Mock Telegram delivery.
        # Wiring and starting the same node later do not invent a second arrival.
        new_inventory[uid]['interfaces'] = [{'name': 'eth0', 'network_id': '1', 'connected_to': 'R1 (e0/0)'}]
        self.m.reconcile(new_inventory)
        self.m.apply_powers({'lab:r': 'up', uid: 'up'})
        self.evaluate()
        reminders = self.push()
        self.assertEqual([n.get('notificationKind') for n in reminders], ['reminder'])

    def test_remove_one_duplicate_resolves_only_that_uid_and_reappearance_pushes(self):
        self.add_host('lab:18')
        self.add_host('lab:19')
        self.assertEqual(len(self.push()), 2)
        for _ in range(2):
            del_inventory = {k: v for k, v in self.inventory.items() if k != 'lab:18'}
            self.m.reconcile(del_inventory)
        self.evaluate()
        states = {r.get('device_uid'): r['state'] for r in self.m.incident_view['incidents'] if r['rule_id'] == 'NET-NODE-002'}
        self.assertEqual(states['lab:18'], 'RESOLVED')
        self.assertNotEqual(states['lab:19'], 'RESOLVED')
        self.push()  # Device removal is a separate existing notification.
        self.m.reconcile(self.inventory)
        self.evaluate()
        notices = self.push()
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]['record']['state'], 'REOPENED')
        self.assertEqual(notices[0]['record']['device_uid'], 'lab:18')

    def test_power_and_interface_cycles_notify_again_within_the_same_minute(self):
        for _ in range(3):
            self.m.apply_powers({'lab:r': 'down'})
            self.evaluate()
            notices = self.push()
            self.assertEqual(len(notices), 1)
            self.assertEqual(notices[0]['record']['event_type'], 'DEVICE_DOWN')
            self.m.apply_powers({'lab:r': 'up'})
            self.m.apply_probe('lab:r', {'reachable': True, 'ports': {'e0/0': 'up'}})
            self.evaluate()
            self.assertEqual(self.push(), [])
        for _ in range(3):
            self.m.apply_probe('lab:r', {'reachable': True, 'ports': {'e0/0': 'down'}, 'port_details': {
                'e0/0': {'admin_status': 'down', 'oper_status': 'down', 'protocol_status': 'down'}}})
            self.evaluate()
            self.assertEqual(len(self.push()), 1)
            self.m.apply_probe('lab:r', {'reachable': True, 'ports': {'e0/0': 'up'}, 'port_details': {
                'e0/0': {'admin_status': 'up', 'oper_status': 'up', 'protocol_status': 'up'}}})
            self.evaluate()
            self.assertEqual(self.push(), [])
        self.assertEqual(self.m.notifier.client.send_text.call_count, 6)

    def test_readd_stopped_vpc_pushes_even_when_rules_missed_the_absent_interval(self):
        uid = 'lab:18'
        self.add_host(uid)
        self.assertEqual(len(self.push()), 1)
        # Advance the incident to ONGOING before deleting the device.
        self.m.observation_revision += 1
        self.evaluate()
        for _ in range(2):
            absent = {k: v for k, v in self.inventory.items() if k != uid}
            self.m.reconcile(absent)
            self.m.reconcile(absent)
            # No rules evaluation in between removal and arrival. EVE reuses
            # the UID; the user has not yet managed to Start the new VPC.
            self.inventory[uid] = {**self.host(uid), 'power_status': 'down'}
            self.m.reconcile(self.inventory)
            self.evaluate()
            notices = self.push()
            self.assertEqual(len(notices), 1)
            self.assertEqual(notices[0]['record']['rule_id'], 'NET-NODE-002')
            self.assertEqual(notices[0]['record']['state'], 'REOPENED')
            self.assertEqual(notices[0]['record']['device_uid'], uid)
            self.m.apply_powers({'lab:r': 'up', uid: 'up'})
            self.evaluate()
            self.assertEqual([n.get('notificationKind') for n in self.push()], ['reminder'])
        self.assertEqual(self.m.notifier.client.send_text.call_count, 5)

    def test_transient_inventory_gap_does_not_create_a_new_appearance(self):
        self.add_host('lab:18')
        self.push()
        episode = self.m.records['lab:18']['observation_episode']
        self.m.reconcile({'lab:r': self.r})  # Only one complete absent scan.
        self.m.reconcile(self.inventory)
        self.evaluate()
        self.assertEqual(self.m.records['lab:18']['observation_episode'], episode)
        self.assertEqual(self.push(), [])

    def test_restart_keeps_current_episode_and_readd_after_absence_is_new(self):
        self.add_host('lab:18')
        self.push()
        episode = self.m.records['lab:18']['observation_episode']
        atomic(self.root/'json/live_state.json', self.m.payload())
        self.m.stop()
        self.m = LiveMonitor(self.root, settings={'merge_full_snapshot': False})
        self.addCleanup(self.m.stop)
        self.m.reconcile(self.inventory)
        self.m.apply_powers({'lab:r': 'up', 'lab:18': 'up'})
        self.m.evaluate_once()
        self.assertEqual(self.m.records['lab:18']['observation_episode'], episode)
        incident = next(r for r in self.m.incident_view['incidents'] if r.get('device_uid') == 'lab:18')
        self.assertEqual(incident['reopen_count'], 0)
        self.m.reconcile({'lab:r': self.r})
        self.m.reconcile({'lab:r': self.r})
        self.assertNotIn('lab:18', self.m.known)
        # Old incident is deliberately still active. A new appearance must
        # reopen it even if no intermediate resolution was evaluated.
        self.m.reconcile(self.inventory)
        self.m.evaluate_once()
        incident = next(r for r in self.m.incident_view['incidents'] if r.get('device_uid') == 'lab:18')
        self.assertEqual(incident['state'], 'NEW')
        self.assertEqual(incident['reopen_count'], 1)

    def test_gateway_outage_is_a_connectivity_alert_not_a_device_outage(self):
        uid = 'lab:vpc'
        host = {**self.host(uid), 'name': 'VPC1', 'interfaces': [
            {'name': 'eth0', 'connected_to': 'R1 (e0/0)', 'network_id': '1'}]}
        self.baseline['nodes'].append({'id': 'end_devices', 'hosts': [{'name': 'VPC1', 'status': 'up'}]})
        atomic(self.root/'json/baseline.json', self.baseline)
        self.inventory[uid] = host
        self.m.reconcile(self.inventory)
        self.m.apply_powers({'lab:r': 'up', uid: 'up'})
        result = {'reachable': True, 'ports': {}, 'gateway_probe': {'target': '10.0.0.1', 'status': 'unreachable'}}
        self.m.apply_probe(uid, result)
        self.m.apply_probe(uid, result)
        self.evaluate()
        devices = {d['uid']: d for d in self.m.payload()['devices']}
        self.assertEqual(devices[uid]['status'], 'up')
        self.assertFalse(any(e['event_type'] == 'DEVICE_DOWN' and e.get('device_uid') == uid for e in self.m.events))
        gateway = next(r for r in self.m.findings['checks'] if r['rule_id'] == 'NET-VPC-001' and r['device'] == 'VPC1')
        self.assertEqual(gateway['status'], 'WARNING')
        notices = self.push()
        self.assertTrue(any(n['record'].get('rule_id') == 'NET-VPC-001' for n in notices))

    def test_restart_absent_unknown_host_resolves_after_confirmed_inventory(self):
        self.add_host('lab:18')
        self.push()
        atomic(self.root/'json/live_state.json', self.m.payload())
        self.m.stop()
        self.m = LiveMonitor(self.root, settings={'merge_full_snapshot': False})
        self.addCleanup(self.m.stop)
        self.m.reconcile({'lab:r': self.r})
        self.m.apply_powers({'lab:r': 'up'})
        self.m.evaluate_once()
        incident = next(r for r in self.m.incident_view['incidents'] if r.get('device_uid') == 'lab:18')
        self.assertNotEqual(incident['state'], 'RESOLVED')
        self.m.reconcile({'lab:r': self.r})
        self.m.evaluate_once()
        incident = next(r for r in self.m.incident_view['incidents'] if r.get('device_uid') == 'lab:18')
        self.assertEqual(incident['state'], 'RESOLVED')

    def test_old_name_only_incident_is_retired_without_deleting_history(self):
        row = {'rule_id': 'NET-NODE-002', 'device': 'VPC', 'field': 'host', 'status': 'WARNING',
               'severity': 'medium', 'actual': 'present', 'incident_key': 'NET-NODE-002:VPC:host'}
        doc = {'actual_collected_at_utc': utc(), 'checks': [row], 'findings': [row]}
        with IncidentDatabase(self.root/'json/live_incidents.db') as db:
            apply_scan(db, doc)
            self.m.incident_view = make_view(db, health={'state': 'HEALTHY'}, result=None, document=doc,
                db_path=db.path, input_path=self.root/'json/live_findings.json')
        self.add_host('lab:18')
        self.m.config_revision += 1
        self.evaluate()
        legacy = next(r for r in self.m.incident_view['incidents'] if r['incident_key'] == row['incident_key'])
        self.assertEqual(legacy['state'], 'RESOLVED')
        self.assertTrue(any(r.get('device_uid') == 'lab:18' and r['state'] != 'RESOLVED' for r in self.m.incident_view['incidents']))

    def test_snapshots_keep_uid_mac_and_dont_overwrite_a_same_name_host(self):
        rows = [self.host('lab:18', '00:50:79:66:68:01'), self.host('lab:19', '00:50:79:66:68:02')]
        model = to_network_model(manual_document(rows))
        self.assertEqual(len(model['nodes']['end_devices']['hosts']), 2)
        path = self.root/'json/snapshot.json'
        atomic(path, {'nodes': []})
        merge_full_snapshot(path, rows)
        saved = json.loads(path.read_text())['nodes'][0]['hosts']
        self.assertEqual({r['observation_uid'] for r in saved}, {'lab:18', 'lab:19'})
        merge_full_snapshot(path, [rows[0]], inventory_complete=True)
        saved = json.loads(path.read_text())['nodes'][0]['hosts']
        self.assertEqual([r['observation_uid'] for r in saved], ['lab:18'])

    def test_rebooting_two_same_name_nodes_produces_two_distinct_outage_notices(self):
        self.add_host('lab:18')
        self.add_host('lab:19')
        self.push()
        for _ in range(2):
            self.m.apply_powers({'lab:r': 'up', 'lab:18': 'down', 'lab:19': 'down'})
            self.evaluate()
            notices = self.push()
            self.assertEqual({n['record']['device_uid'] for n in notices}, {'lab:18', 'lab:19'})
            self.m.apply_powers({'lab:r': 'up', 'lab:18': 'up', 'lab:19': 'up'})
            self.evaluate()
            self.assertEqual([n.get('notificationKind') for n in self.push()], ['reminder', 'reminder'])

    def test_converter_can_select_the_requested_uid_despite_duplicate_names(self):
        raw = {'nodes': [{'uid': uid, 'name': 'VPC', 'template': 'vpcs'} for uid in ('a', 'b')], 'networks': []}
        with patch.object(collector, 'device_links', return_value={}), patch.object(collector, 'make_host',
                side_effect=lambda node, *args: {'name': 'VPC', 'source_uid': node['uid']}):
            result = collector.build_manual_format(raw, selected_uid='b')
        self.assertEqual(result['nodes'][0]['hosts'], [{'name': 'VPC', 'source_uid': 'b'}])

    def test_baseline_mac_match_is_approved_before_an_uncollected_duplicate_name(self):
        baseline = {'nodes': [{'id': 'end_devices', 'hosts': [
            {'name': 'VPC1', 'mac_address': '00:50:79:66:68:01'}]}]}
        actual = {'nodes': [{'id': 'end_devices', 'hosts': [
            {'name': 'VPC1', 'observation_uid': 'new'},
            {'name': 'VPC1', 'observation_uid': 'approved', 'mac_address': '00:50:79:66:68:01'}]}]}
        report = NetworkRuleEngine(self.root/'rules/rules.json').evaluate(baseline, actual, [],
            baseline_name='baseline', actual_name='runtime')
        checks = [r for r in report['checks'] if r['rule_id'] == 'NET-NODE-002']
        self.assertEqual({r['device_uid']: r['status'] for r in checks}, {'approved': 'PASS', 'new': 'WARNING'})


class NotificationRecurrenceTests(unittest.TestCase):
    start = 1800000000

    def at(self, seconds):
        return datetime.fromtimestamp(self.start + seconds, timezone.utc).isoformat()

    def snapshot(self, kind='NEW', seconds=1, event_id=1, rule='NET-ROUTE-001'):
        return {'monitor': {'state': 'live'}, 'incidents': {'monitor': {'safe_to_process': True},
            'incidents': [{'incident_id': 'i', 'rule_id': rule, 'device': 'R1', 'field': 'route',
                'severity': 'high', 'state': 'ONGOING', 'first_seen_utc': self.at(-86400)}],
            'new_events': [{'event_id': event_id, 'incident_id': 'i', 'event_type': kind, 'event_at_utc': self.at(seconds)}]}}

    def test_any_rule_new_and_reopened_are_new_notices_using_event_time(self):
        for rule in ('NET-ROUTE-001', 'NET-OSPF-005', 'NET-IP-001', 'NET-NODE-002'):
            engine = NotificationEngine(self.start)
            engine.update({}, self.start)
            for number, seconds in enumerate((1, 10, 20)):
                data = self.snapshot('NEW' if number == 0 else 'REOPENED', seconds, number + 1, rule)
                self.assertEqual(engine.update(data, self.start + seconds), [])
                notices = engine.update(data, self.start + seconds + GROUP_SECONDS)
                self.assertEqual(len(notices), 1)
                self.assertEqual(notices[0]['timestamp'], self.at(seconds))
                self.assertEqual(engine.update(data, self.start + seconds + GROUP_SECONDS + 1), [])

    def test_first_observation_does_not_drop_a_detection_created_after_startup(self):
        engine = NotificationEngine(self.start)
        data = self.snapshot('NEW', 1, 1, 'NET-NODE-002')
        self.assertEqual(engine.update(data, self.start + 2), [])
        self.assertEqual(len(engine.update(data, self.start + 2 + GROUP_SECONDS)), 1)
        self.assertEqual(engine.update(data, self.start + 8), [])

    def test_fresh_event_retries_after_unsafe_source_instead_of_being_lost(self):
        engine = NotificationEngine(self.start)
        engine.update({}, self.start)
        data = self.snapshot()
        data['incidents']['monitor']['safe_to_process'] = False
        self.assertEqual(engine.update(data, self.start + 1), [])
        data['incidents']['monitor']['safe_to_process'] = True
        self.assertEqual(engine.update(data, self.start + 2), [])
        self.assertEqual(len(engine.update(data, self.start + 2 + GROUP_SECONDS)), 1)

    def test_old_detection_and_updated_ongoing_timestamp_do_not_push(self):
        engine = NotificationEngine(self.start)
        engine.update({}, self.start)
        old = self.snapshot('REOPENED', -120)
        old['incidents']['incidents'][0]['last_seen_utc'] = self.at(1)
        self.assertEqual(engine.update(old, self.start + 1), [])
        self.assertEqual(engine.update(old, self.start + 10), [])

    def test_reconnect_only_announces_latest_opening_of_the_same_incident(self):
        engine = NotificationEngine(self.start)
        engine.update({}, self.start)
        data = self.snapshot('REOPENED', 10, 2)
        data['incidents']['new_events'].append({'event_id': 1, 'incident_id': 'i', 'event_type': 'NEW',
                                               'event_at_utc': self.at(1)})
        engine.update(data, self.start + 10)
        notices = engine.update(data, self.start + 10 + GROUP_SECONDS)
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]['record']['event_type'], 'REOPENED')
        self.assertEqual(notices[0]['timestamp'], self.at(10))
        self.assertNotIn('related_alerts', notices[0]['record'])

    def test_learning_uid_for_the_same_event_does_not_replay_it(self):
        engine = NotificationEngine(self.start)
        engine.update({}, self.start)
        data = {'live_events': [{'event_id': 'original', 'event_type': 'DEVICE_DOWN', 'device': 'R1',
                                 'severity': 'high', 'created_at_utc': self.at(1)}]}
        engine.update(data, self.start + 1)
        self.assertEqual(len(engine.update(data, self.start + 1 + GROUP_SECONDS)), 1)
        data['devices'] = [{'name': 'R1', 'uid': 'newly-known-uid', 'status': 'down'}]
        self.assertEqual(engine.update(data, self.start + 5), [])
        self.assertEqual(engine.update(data, self.start + 8), [])

    def test_live_event_retries_after_source_unavailable_without_replaying_old_events(self):
        engine = NotificationEngine(self.start)
        engine.update({}, self.start)
        data = {'monitor': {'state': 'error'}, 'live_events': [{'event_id': 'fresh', 'event_type': 'DEVICE_DOWN',
                'device': 'R1', 'severity': 'high', 'created_at_utc': self.at(1)}]}
        self.assertEqual(engine.update(data, self.start + 1), [])
        data['monitor']['state'] = 'live'
        engine.update(data, self.start + 2)
        self.assertEqual(len(engine.update(data, self.start + 2 + GROUP_SECONDS)), 1)

    def test_delayed_rule_confirmation_of_port_down_does_not_duplicate_runtime_notice(self):
        engine = NotificationEngine(self.start)
        engine.update({}, self.start)
        live = {'monitor': {'state': 'live'}, 'devices': [{'uid': 'node', 'name': 'R1', 'status': 'up'}],
                'live_events': [{'event_id': 'port1', 'event_type': 'PORT_DOWN', 'device': 'R1', 'device_uid': 'node',
                    'interface': 'e0/0', 'severity': 'high', 'created_at_utc': self.at(1)}]}
        engine.update(live, self.start + 1)
        self.assertEqual(len(engine.update(live, self.start + 1 + GROUP_SECONDS)), 1)
        data = self.snapshot('REOPENED', 5, 99, 'NET-IF-001')
        data['devices'] = live['devices']
        data['incidents']['incidents'][0].update(field='interfaces.e0/0.status', actual='down')
        self.assertEqual(engine.update(data, self.start + 5), [])
        self.assertEqual(engine.update(data, self.start + 8), [])


if __name__ == '__main__':
    unittest.main()
