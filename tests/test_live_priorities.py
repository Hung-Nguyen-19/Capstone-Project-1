"""Offline concurrency and scheduling regressions; no EVE/Telegram access."""
import copy
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from monitoring.auto_collect import AutoCollector
from monitoring.live_eve import EveAdapter
from monitoring.live_monitor import LiveMonitor
from monitoring.observations import CollectionDeferred

ROWS = 'Interface IP-Address OK? Method Status Protocol\nEthernet0/0 10.0.0.1 YES manual up up\n'


class PriorityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.m = LiveMonitor(Path(self.tmp.name), settings={'merge_full_snapshot': False, 'config_workers': 4})
        self.addCleanup(self.m.stop)
        self.item = {'uid': 'r', 'name': 'R1', 'id': 'r', 'type': 'router', 'power_status': 'up',
                     'interfaces': [{'name': 'e0/0', 'status': 'unknown'}]}
        self.m.reconcile({'r': self.item})
        self.m.apply_powers({'r': 'up'})

    def test_failed_attempt_does_not_refresh_valid_ports_and_expires_honestly(self):
        self.m.apply_probe('r', {'reachable': True, 'ports': {'e0/0': 'up'}}, now=100)
        self.m.apply_probe('r', {'reachable': None, 'ports': {}, 'reason': 'Timeout'}, now=110)
        r = self.m.records['r']
        self.assertEqual(r['probe_at'], 100)
        self.assertEqual(r['probe_attempt_at'], 110)
        self.assertEqual(r['next_probe'], 115)
        self.assertEqual(r['probe_error'], 'Timeout')

    def test_old_probe_after_power_cycle_is_discarded(self):
        generation = self.m.records['r']['power_generation']
        self.m.apply_powers({'r': 'down'})
        self.m.apply_powers({'r': 'up'})
        self.m.apply_probe('r', {'reachable': True, 'ports': {'e0/0': 'down'}}, generation=generation)
        self.assertEqual(self.m.records['r']['probe_at'], 0)
        self.assertTrue(self.m.records['r']['recovery_pending'])

    def test_late_config_after_power_cycle_cannot_replace_current_config(self):
        self.m.adapter = Mock()
        self.m.records['r']['config'] = {'name': 'current'}
        def collect(_):
            self.m.apply_powers({'r': 'down'})
            self.m.apply_powers({'r': 'up'})
            return {'name': 'obsolete'}
        self.m.adapter.collect_config.side_effect = collect
        self.m._config_job('r', {**self.item, '_power_generation': 0})
        self.assertEqual(self.m.records['r']['config']['name'], 'current')
        self.assertLessEqual(self.m.records['r']['next_config'], time.time())

    def test_recovered_then_new_then_full_and_reserves_urgent_capacity(self):
        for uid in ['new', 'recovered', 'ordinary2', 'ordinary3', 'ordinary4']:
            item = {**copy.deepcopy(self.item), 'uid': uid, 'name': uid}
            self.m.inventory[uid] = item
            self.m.records[uid] = copy.deepcopy(self.m.records['r'])
        now = time.time()
        for r in self.m.records.values():
            r.update(born=0, next_config=0)
        self.m.records['recovered']['recovery_pending'] = True
        self.m.records['new']['born'] = now
        collector = AutoCollector(self.m)
        selected = collector._select_uids(force_full=True)
        self.assertEqual([uid for uid, _ in selected][:2], ['recovered', 'new'])
        self.assertLessEqual(len(selected), 4)
        self.m.pending_configs.clear()
        for r in self.m.records.values():
            r.update(recovery_pending=False, born=0)
        selected = collector._select_uids()
        self.assertEqual(len(selected), 3)  # fourth slot available for an urgent node

    def test_no_executor_backlog_and_no_wait_for_an_entire_round(self):
        collector = AutoCollector(self.m)
        self.m.adapter = Mock()
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        def collect(_):
            entered.set()
            release.wait(2)
            return {'name': 'R1', 'interfaces': []}
        self.m.adapter.collect_config.side_effect = collect
        result = collector.collect_once(force_full=True)
        self.assertEqual(result['scheduled'], 1)
        self.assertTrue(entered.wait(1))
        self.assertFalse(result['round_finished'])
        self.assertEqual(collector.collect_once()['scheduled'], 0)
        release.set()
        collector.jobs['r'].result(timeout=2)
        self.assertTrue(collector.collect_once()['round_finished'])

    def test_port_dispatch_uses_its_own_deadline(self):
        self.m.probes = Mock()
        self.m.records['r']['next_probe'] = time.time() - 1
        self.m._dispatch_probes()
        self.m.probes.submit.assert_called_once()
        self.assertIn('r', self.m.pending_probes)

    def test_full_config_yields_when_recovery_work_arrives(self):
        self.m.inventory['urgent'] = {**self.item, 'uid': 'urgent'}
        self.m.records['urgent'] = copy.deepcopy(self.m.records['r'])
        self.m.records['urgent'].update(recovery_pending=True, next_config=0)
        self.assertTrue(self.m._should_yield_config({**self.item, '_config_priority': 2}))
        self.assertFalse(self.m._should_yield_config({**self.item, '_config_priority': 0}))
        self.m.adapter = Mock()
        self.m.adapter.collect_config.side_effect = CollectionDeferred()
        self.m._config_job('r', self.item)
        self.assertEqual(self.m.records['r']['config_status'], 'deferred')
        self.assertLessEqual(self.m.records['r']['next_config'], time.time())


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.a = EveAdapter({'eve_host': '127.0.0.1'})
        self.addCleanup(self.a.close)

    def test_leftover_prompt_cannot_complete_the_next_command(self):
        tn = Mock()
        tn.expect.side_effect = [(0, None, b'BO3#'), (0, None, ('show ip interface brief\n' + ROWS + 'BO3#').encode())]
        output = self.a._command(tn, 'show ip interface brief')
        self.assertIn('Ethernet0/0', output)
        tn.write.assert_called_once_with(b'show ip interface brief\r')
        self.assertEqual(tn.expect.call_count, 2)

    def test_missing_interface_rows_is_not_a_successful_probe(self):
        with self.assertRaises(ValueError):
            self.a.interface_observation('BO3#')

    def test_full_config_publishes_port_table_before_remaining_commands(self):
        self.a._console = Mock(return_value=Mock())
        self.a._command = Mock(side_effect=lambda tn, cmd, **kw: ROWS if cmd == 'show ip interface brief' else 'R1#')
        self.a.port_observer = Mock()
        item = {'uid': 'r', '_raw': {}}
        self.a._config_command(item, 'show ip interface brief')
        self.a.port_observer.assert_called_once()
        self.assertEqual(self.a.port_observer.call_args.args[1]['ports'], {'e0/0': 'up'})

    def test_config_yields_before_next_command_when_higher_priority_node_waits(self):
        self.a.collection_yield = lambda device: True
        self.a._console = Mock()
        with self.assertRaises(CollectionDeferred):
            self.a._config_command({'uid': 'r'}, 'show ip route')
        self.a._console.assert_not_called()

    def test_power_api_gets_slot_before_waiting_inventory(self):
        order, entered = [], threading.Event()
        self.a.power_requested.set()
        def inventory():
            entered.set()
            with self.a._api_slot():
                order.append('inventory')
        thread = threading.Thread(target=inventory)
        thread.start()
        self.assertTrue(entered.wait(1))
        try:
            with self.a._api_slot(power=True):
                order.append('power')
        finally:
            self.a.power_requested.clear()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(order, ['power', 'inventory'])

    def test_pending_probe_runs_between_full_config_commands(self):
        item = {'uid': 'r', '_raw': {'template': 'iol'}}
        self.a._console = Mock(return_value=Mock())
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        commands, errors = [], []
        def command(tn, cmd, **kw):
            commands.append(cmd)
            if cmd == 'show running-config':
                entered.set()
                release.wait(2)
            return ROWS if cmd == 'show ip interface brief' else 'R1#'
        self.a._command = command
        def config():
            try:
                self.a._config_command(item, 'show running-config')
                self.a._config_command(item, 'show ip route')
            except Exception as exc:
                errors.append(exc)
        thread = threading.Thread(target=config)
        thread.start()
        self.assertTrue(entered.wait(1))
        self.assertIsNone(self.a.probe(item))
        release.set()
        deadline = time.time() + 2
        result = None
        while result is None and time.time() < deadline:
            result = self.a.probe(item)
            time.sleep(.01)
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(result['ports'], {'e0/0': 'up'})
        self.assertLess(commands.index('show ip interface brief'), commands.index('show ip route'))


if __name__ == '__main__':
    unittest.main()
