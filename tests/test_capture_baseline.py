"""Baseline candidates never reuse caches or replace the approved baseline."""
import copy
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from monitoring.capture_baseline import capture, require_dashboard_stopped
from monitoring.capture_baseline import main
from monitoring.live_monitor import atomic, read_json, flat
from monitoring.live_eve import EveAdapter


class BaselineCaptureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.baseline = self.root/'json/baseline.json'
        atomic(self.baseline, {'approved': 'unchanged'})
        self.before = self.baseline.read_bytes()
        self.inventory = {'r': {'uid': 'r', 'id': 'r1', 'name': 'R1', 'type': 'router', 'interfaces': []},
                          's': {'uid': 's', 'id': 'server_farm', 'name': 'Server_Farm', 'type': 'host', 'interfaces': []}}
        self.configs = {'r': {'collection_status': 'ok', 'interfaces': []},
            's': {'collection_status': 'ok', 'ip': '10.100.0.10', 'mac_collection_status': 'observed', 'mac_address': 'c2:0c:10:38:00:00'}}
        self.adapter = Mock()
        self.adapter.inventory.side_effect = lambda: copy.deepcopy(self.inventory)
        self.adapter.powers.return_value = {'r': 'up', 's': 'up'}
        self.adapter.collect_config.side_effect = lambda device: copy.deepcopy(self.configs[device['uid']])

    def test_fresh_candidate_retains_uid_and_never_writes_baseline_or_cache(self):
        atomic(self.root/'json/live_configs.json', {'s': {'config': {'mac_address': 'old-cache'}}})
        output = capture(self.root, expected_nodes=2, adapter=self.adapter)
        rows = flat(read_json(output))
        self.assertEqual({r['observation_uid'] for r in rows}, {'r', 's'})
        self.assertEqual(next(r for r in rows if r['name'] == 'Server_Farm')['mac_address'], 'c2:0c:10:38:00:00')
        self.assertEqual(self.adapter.collect_config.call_count, 2)
        self.assertEqual(self.baseline.read_bytes(), self.before)

    def test_partial_or_failed_collection_does_not_create_candidate(self):
        for error in ('partial', 'exception'):
            with self.subTest(error=error):
                if error == 'partial': self.configs['s']['collection_status'] = 'partial'
                else: self.adapter.collect_config.side_effect = TimeoutError()
                with self.assertRaises((ValueError, RuntimeError)):
                    capture(self.root, expected_nodes=2, adapter=self.adapter)
                self.assertFalse((self.root/'json/baseline_candidate.json').exists())
                self.assertEqual(self.baseline.read_bytes(), self.before)

    def test_wrong_count_stopped_nodes_and_protected_output_are_rejected(self):
        with self.assertRaises(ValueError): capture(self.root, expected_nodes=18, adapter=self.adapter)
        self.adapter.powers.return_value['s'] = 'down'
        with self.assertRaises(ValueError): capture(self.root, expected_nodes=2, adapter=self.adapter)
        with self.assertRaises(ValueError): capture(self.root, expected_nodes=2, output=self.baseline, adapter=self.adapter)
        self.adapter.collect_config.assert_not_called()
        self.assertEqual(self.baseline.read_bytes(), self.before)

    def test_topology_change_during_collection_rejects_candidate(self):
        self.adapter.inventory.side_effect = [self.inventory, {'r': self.inventory['r']}]
        with self.assertRaises(ValueError): capture(self.root, expected_nodes=2, adapter=self.adapter)
        self.assertFalse((self.root/'json/baseline_candidate.json').exists())

    def test_dashboard_guard_prevents_a_second_live_session(self):
        with patch('urllib.request.urlopen', return_value=Mock(__enter__=Mock(), __exit__=Mock())):
            with self.assertRaises(RuntimeError): require_dashboard_stopped()

    def test_ios_server_uses_host_commands_and_still_requires_running_config(self):
        a = EveAdapter({'eve_host': '127.0.0.1'})
        self.addCleanup(a.close)
        raw = {'uid': 's', 'name': 'Server_Farm', 'template': 'c3725', 'config': {}}
        device = {'uid': 's', 'name': 'Server_Farm', 'type': 'host', '_context': {'nodes': [raw]}}
        a._config_command = Mock(side_effect=lambda d, cmd: 'version 12.4\ninterface FastEthernet0/0' if cmd == 'show running-config' else 'ok')
        with patch('monitoring.live_eve.c.enrich_nodes'), patch('monitoring.live_eve.c.build_device_interfaces'), \
                patch('monitoring.live_eve.c.build_manual_format', return_value={'nodes': [{'id': 'end_devices', 'hosts': [{'name': 'Server_Farm'}]}]}):
            a.collect_config(device)
        self.assertEqual([c.args[1] for c in a._config_command.call_args_list],
            ['show ip interface brief', 'show running-config', 'show ip route', 'show interfaces'])

    def test_only_server_long_commands_have_extended_timeout(self):
        a = EveAdapter({'eve_host': '127.0.0.1'}); self.addCleanup(a.close)
        a._console = Mock(return_value=Mock())
        a._command = Mock(return_value='Server_Farm#')
        a._config_command({'uid': 's', 'name': 'Server_Farm', '_raw': {}}, 'show running-config')
        self.assertEqual(a._command.call_args.kwargs['timeout'], 12)
        a._config_command({'uid': 'r', 'name': 'BO3', '_raw': {}}, 'show running-config')
        self.assertEqual(a._command.call_args.kwargs['timeout'], 4)

    def test_cli_reports_success_on_windows_non_utf8_console(self):
        out = io.BytesIO(); err = io.BytesIO()
        stdout = io.TextIOWrapper(out, encoding='cp1252')
        stderr = io.TextIOWrapper(err, encoding='cp1252')
        with patch('sys.stdout', stdout), patch('sys.stderr', stderr), patch('sys.argv', ['capture_baseline']), \
                patch('monitoring.capture_baseline.require_dashboard_stopped'), \
                patch('monitoring.capture_baseline.capture', return_value=Path('candidate.json')):
            main(); stdout.flush()
        self.assertIn('Đã tạo', out.getvalue().decode('utf-8'))
        stdout.detach(); stderr.detach()


if __name__ == '__main__': unittest.main()
