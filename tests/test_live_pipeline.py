"""Offline regressions for stale flags and the integrated live incident lifecycle."""
import copy
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from dashboard.data_access import load_dashboard
from monitoring.live_eve import EveAdapter
from monitoring.live_monitor import LiveMonitor, atomic, manual_document, merge_full_snapshot, utc
from nettopoai_auto_collect_json_main import parse_ip_brief

PROJECT = Path(__file__).resolve().parents[1]


class InterfaceEvidenceTests(unittest.TestCase):
    def test_full_collection_removes_stale_fields_for_multiple_devices_and_subinterfaces(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'actual.json'
            old, fresh = [], []
            for name in ('BO1', 'BO2', 'Core_Switch', 'Server_Farm'):
                old.append({'name': name, 'interfaces': [
                    {'name': 'e0/0', 'admin_status': 'down', 'shutdown': True, 'ip_address': 'old'},
                    {'name': 'e0/0.10', 'admin_status': 'down', 'shutdown': True, 'vlan': 10},
                ]})
                fresh.append({'name': name, 'config_updated_at': utc(), 'interfaces': [
                    {'name': 'e0/0', 'status': 'up'}, {'name': 'e0/0.10', 'status': 'up'},
                ]})
            atomic(path, {'nodes': old})
            merge_full_snapshot(path, fresh)
            for device in json.loads(path.read_text())['nodes']:
                for port in device['interfaces']:
                    self.assertNotIn('shutdown', port)
                    self.assertNotIn('admin_status', port)
                    self.assertNotIn('ip_address', port)
                    self.assertNotIn('vlan', port)

    def test_runtime_only_merge_preserves_ip_but_never_inherits_stale_shutdown(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'actual.json'
            atomic(path, {'nodes': [{'name': 'R1', 'interfaces': [
                {'name': 'e0/0', 'admin_status': 'down', 'shutdown': True, 'ip_address': '10.0.0.1'},
            ]}]})
            merge_full_snapshot(path, [{'name': 'R1', 'interfaces': [{'name': 'e0/0', 'status': 'unknown'}]}])
            port = json.loads(path.read_text())['nodes'][0]['interfaces'][0]
            self.assertEqual(port['ip_address'], '10.0.0.1')
            self.assertNotIn('admin_status', port)
            self.assertNotIn('shutdown', port)

    def test_stale_config_is_not_retimestamped_as_current_ip_or_ospf_evidence(self):
        report = manual_document([{'name': 'R1', 'id': 'r1', 'status': 'up', 'config_stale': True,
            'collection_status': 'failed', 'ospf': {'router_id': 'old'},
            'interfaces': [{'name': 'e0/0', 'status': 'up', 'admin_status': 'up', 'shutdown': False, 'ip_address': 'old'}]}])
        node = report['nodes'][0]
        self.assertNotIn('ospf', node)
        self.assertNotIn('ip_address', node['interfaces'][0])
        self.assertEqual(node['interfaces'][0]['admin_status'], 'up')

    def test_admin_state_distinguishes_shutdown_from_link_down(self):
        rows = parse_ip_brief('''Interface IP-Address OK? Method Status Protocol
Ethernet0/0 10.0.0.1 YES manual up up
Ethernet0/1 unassigned YES unset down down
Ethernet0/2 unassigned YES unset administratively down down''')
        self.assertEqual(rows['Ethernet0/0']['admin_status'], 'up')
        self.assertEqual(rows['Ethernet0/1']['admin_status'], 'up')
        self.assertEqual(rows['Ethernet0/2']['admin_status'], 'down')

    def test_cisco_probe_keeps_all_ports_and_their_admin_evidence(self):
        adapter = EveAdapter({'eve_host': '127.0.0.1'})
        try:
            adapter._console = Mock(return_value=Mock())
            adapter._command = Mock(return_value='''Interface IP-Address OK? Method Status Protocol
Ethernet0/0 10.0.0.1 YES manual up up
Ethernet0/1 unassigned YES unset administratively down down''')
            result = adapter.probe({'uid': 'fake:1', '_raw': {'template': 'iol'}})
            self.assertEqual(result['ports'], {'e0/0': 'up', 'e0/1': 'down'})
            self.assertEqual(result['port_details']['e0/0']['admin_status'], 'up')
            self.assertEqual(result['port_details']['e0/1']['admin_status'], 'down')
        finally:
            adapter.close()


class LivePipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.baseline = {'metadata': {'collected_at_utc': utc()}, 'nodes': [{
            'id': 'r1', 'name': 'R1', 'type': 'router', 'status': 'up',
            'interfaces': [{'name': 'e0/0', 'status': 'up', 'protocol_status': 'up'}],
        }]}
        atomic(self.root / 'json/baseline.json', self.baseline)
        atomic(self.root / 'json/Auto_Collect.json', self.baseline)
        rules = self.root / 'rules/rules.json'
        rules.parent.mkdir()
        rules.write_bytes((PROJECT / 'rules/rules.json').read_bytes())
        self.legacy = {'incidents': [{'incident_id': 'old', 'state': 'NEW', 'first_seen_utc': '2026-11-07T00:00:00Z'}]}
        atomic(self.root / 'json/incidents.json', self.legacy)
        self.monitor = LiveMonitor(self.root, settings={'enabled': True, 'merge_full_snapshot': False})
        self.addCleanup(self.monitor.stop)
        self.item = {'uid': 'fake:1', 'id': 'r1', 'name': 'R1', 'type': 'router', 'power_status': 'up',
                     'interfaces': [{'name': 'e0/0', 'status': 'unknown'}]}
        self.monitor.reconcile({'fake:1': self.item})
        self.monitor.apply_powers({'fake:1': 'up'})
        self.monitor.records['fake:1']['config_updated_at'] = utc()

    def observe(self, state):
        self.monitor.apply_probe('fake:1', {'reachable': True, 'ports': {'e0/0': state}, 'port_details': {
            'e0/0': {'admin_status': state, 'oper_status': state, 'protocol_status': state},
        }})
        return self.monitor.evaluate_once()

    def incident(self, view):
        return next(row for row in view['incidents'] if row['rule_id'] == 'NET-IF-004')

    def test_runtime_evidence_drives_new_ongoing_resolved_and_reopened_without_config_round(self):
        first = self.incident(self.observe('down'))
        self.assertEqual(first['state'], 'NEW')
        self.assertEqual(first['occurrence_count'], 1)
        self.assertIsNone(self.monitor.evaluate_once())
        ongoing = self.incident(self.observe('down'))
        self.assertEqual(ongoing['state'], 'ONGOING')
        self.assertEqual(ongoing['occurrence_count'], 2)
        resolved = self.incident(self.observe('up'))
        self.assertEqual(resolved['state'], 'RESOLVED')
        reopened = self.incident(self.observe('down'))
        self.assertEqual(reopened['state'], 'NEW')
        self.assertEqual(reopened['incident_id'], first['incident_id'])
        self.assertEqual(reopened['reopen_count'], 1)
        self.assertEqual(json.loads((self.root / 'json/incidents.json').read_text()), self.legacy)
        self.assertTrue((self.root / 'json/live_incidents.db').is_file())

    def test_unknown_vpc_opens_once_and_feeds_popup_and_telegram_without_cli(self):
        notifier = self.monitor.notifier
        notifier.client = Mock()
        notifier.client.status.return_value = {'enabled': True, 'configured': True}
        notifier.client.send_text.return_value = {'ok': True}
        start = time.time()
        self.monitor.evaluate_once()
        with patch('monitoring.notifications.time.time', return_value=start):
            notifier.observe({**self.monitor.payload(), 'incidents': self.monitor.incident_view})
        stranger = {'uid': 'fake:vpc', 'id': 'vpc_demo', 'name': 'VPC_DEMO', 'type': 'host',
                    'power_status': 'up', 'interfaces': []}
        inventory = {'fake:1': self.item, 'fake:vpc': stranger}
        self.monitor.reconcile(inventory)
        self.monitor.apply_powers({'fake:1': 'up', 'fake:vpc': 'up'})
        view = self.monitor.evaluate_once()
        incident = next(r for r in view['incidents'] if r['rule_id'] == 'NET-NODE-002')
        self.assertEqual((incident['device'], incident['state'], incident['severity']), ('VPC_DEMO', 'NEW', 'medium'))
        self.assertEqual(self.monitor.records['fake:vpc']['config_status'], 'pending')
        for seconds in (1, 6):
            with patch('monitoring.notifications.time.time', return_value=start + seconds):
                notifier.observe({**self.monitor.payload(), 'incidents': view})
        self.assertEqual(len(notifier.snapshot()), 1)
        self.assertEqual(notifier.snapshot()[0]['record']['rule_id'], 'NET-NODE-002')
        self.assertEqual(notifier.pending.qsize(), 1)
        notifier.deliver(notifier.pending.get_nowait())
        notifier.client.send_text.assert_called_once()
        self.assertIn('VPC_DEMO', notifier.client.send_text.call_args.args[0])
        self.assertIn('MEDIUM', notifier.client.send_text.call_args.args[0])
        self.monitor.apply_powers({'fake:1': 'up', 'fake:vpc': 'up'})
        self.monitor.observation_revision += 1
        view = self.monitor.evaluate_once()
        self.assertEqual(next(r for r in view['incidents'] if r['rule_id'] == 'NET-NODE-002')['state'], 'ONGOING')
        with patch('monitoring.notifications.time.time', return_value=start + 12):
            self.assertEqual(notifier.observe({**self.monitor.payload(), 'incidents': view}), [])

    def test_unknown_vpc_resolves_after_confirmed_removal_and_reopens_if_readded(self):
        stranger = {'uid': 'fake:vpc', 'id': 'vpc_demo', 'name': 'VPC_DEMO', 'type': 'host',
                    'power_status': 'up', 'interfaces': []}
        inventory = {'fake:1': self.item, 'fake:vpc': stranger}
        self.monitor.reconcile(inventory)
        first = self.monitor.evaluate_once()
        incident = next(r for r in first['incidents'] if r['rule_id'] == 'NET-NODE-002')
        self.monitor.reconcile({'fake:1': self.item})
        self.assertIn('fake:vpc', self.monitor.inventory)
        self.monitor.reconcile({'fake:1': self.item})
        resolved = self.monitor.evaluate_once()
        self.assertEqual(next(r for r in resolved['incidents'] if r['incident_id'] == incident['incident_id'])['state'], 'RESOLVED')
        self.monitor.reconcile(inventory)
        reopened = self.monitor.evaluate_once()
        self.assertTrue(any(e['event_type'] == 'REOPENED' for e in reopened['recent_events']))

    def test_accepting_vpc_in_baseline_resolves_its_unknown_device_incident(self):
        stranger = {'uid': 'fake:vpc', 'id': 'vpc_demo', 'name': 'VPC_DEMO', 'type': 'host',
                    'power_status': 'up', 'interfaces': []}
        self.monitor.reconcile({'fake:1': self.item, 'fake:vpc': stranger})
        self.monitor.evaluate_once()
        baseline = copy.deepcopy(self.baseline)
        baseline['nodes'].append({'id': 'end_devices', 'hosts': [{'name': 'VPC_DEMO'}]})
        atomic(self.root / 'json/baseline.json', baseline)
        self.monitor.config_revision += 1
        view = self.monitor.evaluate_once()
        self.assertEqual(next(r for r in view['incidents'] if r['rule_id'] == 'NET-NODE-002')['state'], 'RESOLVED')

    def test_own_merged_snapshot_never_replaces_newer_clean_configuration(self):
        config = copy.deepcopy(self.monitor.records['fake:1']['config'])
        stamp = self.monitor.records['fake:1']['config_updated_at']
        dirty = copy.deepcopy(self.baseline)
        dirty['metadata']['source'] = 'automatic_eve_cli_ssh_live_merge'
        dirty['metadata']['collected_at_utc'] = utc()
        dirty['nodes'][0]['interfaces'][0].update(admin_status='down', shutdown=True)
        atomic(self.root / 'json/Auto_Collect.json', dirty)
        self.monitor._sync_seed()
        self.assertEqual(self.monitor.records['fake:1']['config'], config)
        self.assertEqual(self.monitor.records['fake:1']['config_updated_at'], stamp)

    def test_fresh_up_probe_overrides_saved_shutdown_for_every_port(self):
        record = self.monitor.records['fake:1']
        record['config']['interfaces'][0].update(admin_status='down', shutdown=True)
        self.monitor.apply_probe('fake:1', {'reachable': True, 'ports': {'e0/0': 'up'}, 'port_details': {
            'e0/0': {'admin_status': 'up', 'protocol_status': 'up', 'oper_status': 'up'},
        }})
        port = self.monitor.payload()['devices'][0]['interfaces'][0]
        self.assertEqual(port['admin_status'], 'up')
        self.assertIs(port['shutdown'], False)

    def test_lost_source_does_not_resolve_an_existing_incident(self):
        first = self.incident(self.observe('down'))
        self.monitor.apply_powers({'fake:1': 'up'}, now=time.time() - 1000)
        view = self.monitor.evaluate_once()
        self.assertFalse(view['monitor']['safe_to_process'])
        self.assertEqual(self.incident(view)['state'], first['state'])

    def test_subinterfaces_use_the_same_fresh_evidence_as_physical_ports(self):
        record = self.monitor.records['fake:1']
        record['config']['interfaces'] = [
            {'name': 'e0/0', 'sub_interfaces': [{'vlan_id': 10, 'admin_status': 'down', 'shutdown': True}]},
            {'name': 'e0/0.20', 'parent_interface': 'e0/0', 'admin_status': 'down', 'shutdown': True},
        ]
        self.monitor.apply_probe('fake:1', {'reachable': True, 'ports': {'e0/0': 'up', 'e0/0.10': 'up', 'e0/0.20': 'up'}})
        ports = self.monitor.payload()['devices'][0]['interfaces']
        for port in (ports[0]['sub_interfaces'][0], ports[1]):
            self.assertEqual(port['admin_status'], 'up')
            self.assertIs(port['shutdown'], False)

    def test_restart_prefers_new_manual_collection_over_older_cache(self):
        old = copy.deepcopy(self.baseline['nodes'][0])
        old['interfaces'][0].update(admin_status='down', shutdown=True)
        atomic(self.root / 'json/live_configs.json', {'fake:1': {'config': old, 'updated_at': '2000-01-01T00:00:00+00:00'}})
        other = LiveMonitor(self.root, settings={'enabled': True, 'merge_full_snapshot': False})
        self.addCleanup(other.stop)
        other.reconcile({'fake:1': self.item})
        self.assertNotIn('shutdown', other.records['fake:1']['config']['interfaces'][0])
        self.assertEqual(other.records['fake:1']['config_updated_at'], self.baseline['metadata']['collected_at_utc'])

    def test_api_data_uses_live_incidents_and_retains_legacy_only_as_archive(self):
        view = self.observe('down')
        atomic(self.root / 'json/live_state.json', self.monitor.payload())
        with patch.dict('os.environ', {'NETTOPO_LIVE_ENABLED': '1'}):
            data = load_dashboard(self.root)
        self.assertEqual(data['alert_source'], 'live')
        self.assertEqual(data['incidents']['source'], 'live')
        self.assertEqual(data['incidents']['incidents'], view['incidents'])
        self.assertEqual(data['archived_incidents'], self.legacy)
        self.assertNotIn('old', [row['incident_id'] for row in data['incidents']['incidents']])
        self.assertIn('live_findings.json', data['incidents']['monitor']['input_file'])

    def test_live_startup_never_falls_back_to_old_active_incidents(self):
        with patch.dict('os.environ', {'NETTOPO_LIVE_ENABLED': '1'}):
            data = load_dashboard(self.root)
        self.assertEqual(data['incidents']['incidents'], [])
        self.assertEqual(data['archived_incidents'], self.legacy)


if __name__ == '__main__':
    unittest.main()
