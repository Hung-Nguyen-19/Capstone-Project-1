"""Inventory wakeups use the existing worker; no real EVE calls or sleeps."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from monitoring.live_monitor import LiveMonitor
from monitoring.live_eve import EveAdapter


class InventoryWakeupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.m = LiveMonitor(Path(tmp.name), settings={'merge_full_snapshot': False,
            'power_interval': 20, 'status_interval': 20, 'topology_interval': 30, 'full_config_interval': 180})
        self.addCleanup(self.m.stop)
        self.router = {'uid': 'r', 'id': 'r', 'name': 'R1', 'type': 'router', 'power_status': 'up', 'interfaces': []}
        self.host = {'uid': 'v', 'id': 'v', 'name': 'VPC9', 'type': 'host', 'power_status': 'down', 'interfaces': []}
        self.m.reconcile({'r': self.router})
        self.m.apply_powers({'r': 'up'})
        self.clock = 0

    def run_with_early_scan(self, fail_early=False):
        calls, waits = [], []
        def fetch():
            calls.append(self.clock)
            if self.clock == 20 and fail_early:
                raise TimeoutError('EVE not ready')
            return copy.deepcopy({'r': self.router} if self.clock == 0 else {'r': self.router, 'v': self.host})
        self.m.adapter = Mock()
        self.m.adapter.inventory.side_effect = fetch
        def wait(timeout):
            waits.append(timeout)
            if len(waits) == 1:
                return False  # Initial regular scan, t=0.
            if len(waits) == 2:
                self.clock = 20
                self.m.apply_powers({'r': 'up', 'v': 'down'})
                self.m.apply_powers({'r': 'up', 'v': 'down'})  # Coalesced.
                return True
            if len(waits) == 3:
                self.clock = 30
                return False  # Original regular deadline is unchanged.
            self.m.stop_event.set()
            return True
        with patch('monitoring.live_monitor.time.monotonic', side_effect=lambda: self.clock), \
                patch.object(self.m.inventory_wakeup, 'wait', side_effect=wait):
            self.m._inventory_loop()
        return calls, waits

    def test_new_power_uid_wakes_inventory_without_moving_regular_deadline(self):
        calls, waits = self.run_with_early_scan()
        self.assertEqual(calls, [0, 20, 30])
        self.assertEqual(waits[:3], [0, 30, 10])
        self.assertIn('v', self.m.inventory)
        self.assertEqual(len([e for e in self.m.events if e['event_type'] == 'DEVICE_ADDED']), 1)
        self.assertFalse(self.m.inventory_requested_uids)
        self.assertEqual([self.m.settings[k] for k in ('power_interval', 'status_interval', 'topology_interval', 'full_config_interval')], [20, 20, 30, 180])

    def test_failed_early_scan_keeps_inventory_and_does_not_hot_loop(self):
        calls, waits = self.run_with_early_scan(fail_early=True)
        self.assertEqual(calls, [0, 20, 30])
        self.assertEqual(waits[2], 10)
        self.assertIn('r', self.m.inventory)
        self.assertIn('v', self.m.inventory)
        self.assertFalse(any(e['event_type'] == 'DEVICE_REMOVED' for e in self.m.events))

    def test_known_power_changes_do_not_request_inventory(self):
        self.m.apply_powers({'r': 'down'})
        self.m.apply_powers({'r': 'up'})
        self.assertFalse(self.m.inventory_wakeup.is_set())

    def test_in_flight_inventory_satisfies_a_concurrent_power_wakeup(self):
        def fetch():
            self.m.apply_powers({'r': 'up', 'v': 'down'})
            self.assertTrue(self.m.inventory_wakeup.is_set())
            return copy.deepcopy({'r': self.router, 'v': self.host})
        self.m.adapter = Mock()
        self.m.adapter.inventory.side_effect = fetch
        waits = []
        def wait(timeout):
            waits.append(timeout)
            if len(waits) > 1:
                self.m.stop_event.set()
            return False
        with patch('monitoring.live_monitor.time.monotonic', return_value=0), \
                patch.object(self.m.inventory_wakeup, 'wait', side_effect=wait):
            self.m._inventory_loop()
        self.assertEqual(self.m.adapter.inventory.call_count, 1)
        self.assertEqual(waits, [0, 30])
        self.assertFalse(self.m.inventory_requested_uids)


class SessionPathTests(unittest.TestCase):
    def setUp(self):
        self.a = EveAdapter({'eve_host': '127.0.0.1', 'lab': '/fake.unl'})
        self.addCleanup(self.a.close)
        self.a.session = Mock()
        self.a.authenticated = True

    def response(self, status=200, payload=None):
        r = Mock(status_code=status, ok=status < 400, text='session timed out' if status == 412 else '')
        r.json.return_value = payload if payload is not None else {'status': 'success', 'data': {}}
        return r

    def test_inventory_request_can_reauthenticate_without_waiting_for_power_interval(self):
        self.a.session.get.side_effect = [self.response(), self.response(412), self.response()]
        self.a.session.post.return_value = self.response()
        with self.assertLogs(self.a.diagnostics, level='INFO') as log, patch('builtins.print') as terminal:
            self.a.request('/nodes', power=True)
            self.a.request('/nodes/19/interfaces')
        self.a.session.post.assert_called_once()
        self.assertEqual(self.a.session.get.call_count, 3)
        self.assertTrue(any('Logging in for topology' in message for message in log.output))
        terminal.assert_not_called()

    def test_healthy_power_and_inventory_reuse_the_existing_login(self):
        self.a.session.get.return_value = self.response()
        self.a.request('/nodes', power=True)
        self.a.request('/nodes')
        self.a.request('/nodes/19/interfaces')
        self.assertEqual(self.a.session.get.call_count, 3)
        self.a.session.post.assert_not_called()

    def test_generic_api_error_also_requires_login_under_existing_policy(self):
        self.a.session.get.side_effect = [self.response(payload={'status': 'error'}), self.response()]
        self.a.session.post.return_value = self.response()
        with patch('builtins.print'):
            with self.assertRaises(RuntimeError):
                self.a.request('/nodes/19/interfaces')
            self.assertFalse(self.a.authenticated)
            self.a.request('/nodes', power=True)
        self.a.session.post.assert_called_once()

    def test_port_probe_timeout_never_calls_eve_login(self):
        self.a._console = Mock(side_effect=TimeoutError())
        self.a.request = Mock()
        for _ in range(3):
            result = self.a.probe({'uid': 'v', '_raw': {'template': 'vpcs'}})
            self.assertIsNone(result['reachable'])
        self.a.request.assert_not_called()
        self.a.session.post.assert_not_called()


if __name__ == '__main__':
    unittest.main()
