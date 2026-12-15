"""Live monitoring regression tests, using fake EVE/device observations only."""
import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from monitoring.live_monitor import LiveMonitor, atomic, expire_payload, edges_of
from monitoring.live_eve import EveAdapter


def item(uid='lab:1', name='R1', peer='R2'):
    return {'uid': uid, 'id': name.lower(), 'name': name, 'type': 'router', 'power_status': 'up',
            'interfaces': [{'name': 'e0/0', 'status': 'unknown', 'connected_to': peer+' (e0/0)',
                            'peers': [{'device': peer, 'interface': 'e0/0'}], 'network_id': '1'}]}


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.monitor = LiveMonitor(self.root, settings={'enabled': True})
        self.now = time.time()
        self.monitor.reconcile({'lab:1': item()}, self.now)
        self.monitor.apply_powers({'lab:1': 'up'}, self.now)

    def tearDown(self):
        self.monitor.stop()
        self.tmp.cleanup()

    def device(self, now=None):
        return self.monitor.payload(self.now if now is None else now)['devices'][0]

    def test_first_scan_no_device_added_alert(self):
        self.assertFalse(any(e['event_type'] == 'DEVICE_ADDED' for e in self.monitor.events))

    def test_running_without_observation_is_unknown(self):
        # EVE's node power state is authoritative for non-VPC devices.  A
        # missing optional CLI probe must not make a running router UNKNOWN.
        self.assertEqual(self.device()['status'], 'up')
        self.assertEqual(self.device()['power_status'], 'up')

    def test_single_port_down_does_not_turn_off_device(self):
        self.monitor.apply_probe('lab:1', {'reachable': True, 'ports': {'e0/0': 'down'}}, self.now)
        self.assertEqual(self.device()['status'], 'up')
        self.assertEqual(self.device()['interfaces'][0]['status'], 'down')

    def test_stopped_device_is_down_immediately_and_late_probe_ignored(self):
        self.monitor.apply_powers({'lab:1': 'down'}, self.now)
        self.monitor.apply_probe('lab:1', {'reachable': True, 'ports': {'e0/0': 'up'}}, self.now)
        self.assertEqual(self.device()['status'], 'down')
        self.assertEqual(self.device()['interfaces'][0]['status'], 'down')

    def test_power_recovery_does_not_reuse_old_probe(self):
        self.monitor.apply_probe('lab:1', {'reachable': True, 'ports': {'e0/0': 'up'}}, self.now)
        self.monitor.apply_powers({'lab:1': 'down'}, self.now)
        self.monitor.apply_powers({'lab:1': 'up'}, self.now)
        self.assertEqual(self.device()['status'], 'up')
        self.assertEqual(self.device()['interfaces'][0]['status'], 'unknown')

    def test_source_expiry_is_unknown_not_down(self):
        self.monitor.apply_probe('lab:1', {'reachable': True, 'ports': {'e0/0': 'up'}}, self.now)
        data = expire_payload(self.monitor.payload(self.now), self.now+30)
        self.assertEqual(data['monitor']['state'], 'stale')
        self.assertEqual(data['devices'][0]['status'], 'unknown')
        self.assertEqual(data['devices'][0]['interfaces'][0]['status'], 'unknown')

    def test_probe_expiry_while_eve_is_alive(self):
        self.monitor.apply_probe('lab:1', {'reachable': True, 'ports': {'e0/0': 'up'}}, self.now)
        self.monitor.apply_powers({'lab:1': 'up'}, self.now+30)
        self.assertEqual(self.device(self.now+30)['status'], 'up')

    def test_new_node_with_ports_and_one_notification(self):
        inventory = {'lab:1': item(), 'lab:2': item('lab:2', 'R2', 'R1')}
        self.monitor.reconcile(inventory, self.now+1)
        self.monitor.reconcile(inventory, self.now+2)
        data = self.monitor.payload(self.now+2)
        self.assertEqual(len(data['devices']), 2)
        self.assertEqual(data['edges'], [('R1', 'R2')])
        self.assertEqual(len([e for e in self.monitor.events if e['event_type']=='DEVICE_ADDED']), 1)
        self.assertTrue(data['devices'][1]['new_device'])

    def test_delete_requires_two_successful_scans(self):
        self.monitor.reconcile({}, self.now+1)
        self.assertEqual(len(self.monitor.inventory), 1)
        self.monitor.reconcile({}, self.now+2)
        self.assertEqual(len(self.monitor.inventory), 0)

    def test_returning_node_clears_pending_removal(self):
        self.monitor.reconcile({}, self.now+1)
        self.monitor.reconcile({'lab:1': item()}, self.now+2)
        self.monitor.reconcile({}, self.now+3)
        self.assertEqual(len(self.monitor.inventory), 1)

    def test_gateway_failure_never_turns_off_a_running_vpc(self):
        self.monitor.reconcile({'lab:1': {**item(), 'type': 'host', '_raw': {'template': 'vpcs'}}}, self.now)
        result = {'reachable': True, 'ports': {}, 'gateway_probe': {'status':'unreachable', 'target':'10.0.0.1'}}
        self.monitor.apply_probe('lab:1', result, self.now)
        self.assertEqual(self.device()['status'], 'up')
        self.monitor.apply_probe('lab:1', result, self.now+1)
        failed = self.device(self.now+1)
        self.assertEqual(failed['status'], 'up')
        self.assertEqual(failed['power_status'], 'up')
        self.assertEqual(failed['gateway_probe']['consecutive_failures'], 2)
        self.assertIn('gateway', failed['status_reason'])
        result['gateway_probe']['status'] = 'reachable'
        self.monitor.apply_probe('lab:1', result, self.now+2)
        self.assertEqual(self.device(self.now+2)['status'], 'up')
        self.monitor.apply_powers({'lab:1': 'down'}, self.now+3)
        self.assertEqual(self.device(self.now+3)['status'], 'down')

    def test_restart_prunes_old_known_uid_only_after_two_complete_inventories(self):
        atomic(self.root/'json/live_known.json', ['lab:1', 'lab:18'])
        restored = LiveMonitor(self.root, settings={'merge_full_snapshot': False})
        self.addCleanup(restored.stop)
        restored.reconcile({'lab:1': item()}, self.now)
        self.assertIn('lab:18', restored.known)
        restored.reconcile({'lab:1': item()}, self.now+30)
        self.assertNotIn('lab:18', restored.known)
        restored.reconcile({'lab:1': item(), 'lab:18': {**item('lab:18', 'VPC9'), 'type': 'host'}}, self.now+60)
        added = [e for e in restored.events if e['event_type'] == 'DEVICE_ADDED']
        self.assertEqual([e['device_uid'] for e in added], ['lab:18'])

    def test_running_vpc_is_up_before_first_gateway_probe(self):
        self.monitor.reconcile({'lab:1': {**item(), 'type': 'host', '_raw': {'template': 'vpcs'}}}, self.now)
        device = self.device()
        self.assertEqual(device['status'], 'up')
        self.assertIn('gateway', device['status_reason'])

    def test_unknown_probe_is_not_down(self):
        for _ in range(3):
            self.monitor.apply_probe('lab:1', {'reachable': None, 'ports': {}}, self.now)
        self.assertEqual(self.device()['status'], 'up')

    def test_preserve_config_ip_and_connected_subinterfaces_only(self):
        self.monitor.records['lab:1']['config'] = {'interfaces': [
            {'name':'Ethernet0/0','ip_address':'10.0.0.2'},
            {'name':'e0/0.10','type':'subinterface','parent_interface':'e0/0','ip_address':'10.1.0.1'},
            {'name':'e0/2.20','type':'subinterface','parent_interface':'e0/2'},
            {'name':'e0/3','ip_address':'10.3.0.1'}]}
        ports = self.device()['interfaces']
        self.assertEqual([p['name'] for p in ports], ['e0/0','e0/0.10'])
        self.assertEqual(ports[0]['ip_address'],'10.0.0.2')

    def test_reused_name_with_new_uuid_does_not_inherit_config(self):
        self.monitor.records['lab:1']['config'] = {'secret_marker': 'old_config'}
        self.monitor.reconcile({'lab:new_uuid': item('lab:new_uuid')}, self.now+1)
        self.assertEqual(self.monitor.records['lab:new_uuid']['config'], {})

    def test_request_queues_only_selected_device(self):
        self.monitor.reconcile({'lab:1': item(), 'lab:2': item('lab:2', 'R2')}, self.now)
        self.monitor.request_config('lab:2')
        self.assertEqual(self.monitor.config_requests, {'lab:2'})
        with self.assertRaises(KeyError):
            self.monitor.request_config('not_in_lab')

    def test_config_update_persists_and_never_writes_baseline(self):
        class Adapter:
            def collect_config(self, device):
                return {'name': device['name'], 'type':'router', 'ospf':{'router_id':'1.1.1.1'}, 'interfaces':[]}
            def close(self): pass
        self.monitor.adapter = Adapter()
        baseline = self.root/'json/baseline.json'
        atomic(baseline, {'never':'change'})
        before = baseline.read_bytes()
        self.monitor._config_job('lab:1', item())
        self.assertEqual(self.monitor.records['lab:1']['config_status'],'ready')
        self.assertEqual(baseline.read_bytes(), before)
        restored = LiveMonitor(self.root)
        restored.reconcile({'lab:1': item()}, self.now)
        self.assertEqual(restored.records['lab:1']['config']['ospf']['router_id'], '1.1.1.1')
        restored.stop()

    def test_multicast_segment_peers_preserved(self):
        a,b,c = item(), item('lab:2','R2','R1'), item('lab:3','R3','R1')
        a['interfaces'][0]['peers'].append({'device':'R3','interface':'e0/0'})
        self.assertIn(('R1','R3'), edges_of([a,b,c]))


class AdapterTests(unittest.TestCase):
    def test_api_412_reauthenticates_and_recovers(self):
        class Response:
            def __init__(self, status, body):
                self.status_code = status
                self.text = body
                self.ok = status < 400
            def json(self):
                if 'nodes' in self.text:
                    return {'data': {'nodes': []}}
                return {'status': 'success'} if self.status_code == 200 else {'status': 'error'}
            def raise_for_status(self):
                if not self.ok:
                    raise RuntimeError(self.text)

        class Cookies:
            def clear(self):
                pass

        class Session:
            def __init__(self):
                self.cookies = Cookies()
                self.get_count = 0
                self.login_count = 0
            def post(self, *args, **kwargs):
                self.login_count += 1
                return Response(200, '{"status":"success"}')
            def get(self, *args, **kwargs):
                self.get_count += 1
                if self.get_count == 1:
                    return Response(412, '{"status":"unauthorized","message":"session timed out"}')
                return Response(200, '{"data":{"nodes":[]}}')
            def close(self):
                pass

        adapter = EveAdapter({'eve_host': '127.0.0.1', 'lab': '/fake.unl'})
        adapter.session = Session()
        self.assertEqual(adapter.request('/nodes'), {'nodes': []})
        self.assertEqual(adapter.session.login_count, 2)
        self.assertEqual(adapter.session.get_count, 2)
        adapter.close()

    def test_api_inventory_filters_unused_ports_and_keeps_host_ports(self):
        adapter = EveAdapter({'eve_host':'127.0.0.1', 'lab':'/fake.unl'})
        data = {
            '/nodes': {'1': {'id':1,'uuid':'u1','name':'R_NEW','template':'iol','status':2,'url':'telnet://localhost:32001'},
                       '2': {'id':2,'uuid':'u2','name':'VPC_NEW','template':'vpcs','status':2,'url':'telnet://localhost:32002'}},
            '/nodes/1/interfaces': {'ethernet': {'0':{'name':'e0/0','network_id':1}, '1':{'name':'e0/1','network_id':0}}},
            '/nodes/2/interfaces': {'ethernet': {'0':{'name':'eth0','network_id':1}}},
            '/networks': {'1':{'id':1,'name':'LAN','type':'bridge'}}}
        adapter.request = lambda path, **kwargs: copy.deepcopy(data[path])
        inventory = adapter.inventory()
        self.assertEqual(len(inventory), 2)
        rows = list(inventory.values())
        self.assertEqual(len(rows[0]['interfaces']),1)
        self.assertEqual(rows[1]['interfaces'][0]['name'],'eth0')
        self.assertEqual(rows[0]['interfaces'][0]['connected_to'],'VPC_NEW (eth0)')
        self.assertEqual(adapter.powers(), {'/fake.unl:u1':'up','/fake.unl:u2':'up'})

    def test_incomplete_inventory_raises_instead_of_deleting_links(self):
        adapter = EveAdapter({'eve_host':'127.0.0.1'})
        def request(path):
            if path == '/nodes': return {'1': {'id':1,'name':'R1'}}
            raise TimeoutError()
        adapter.request = request
        with self.assertRaises(TimeoutError): adapter.inventory()

    def test_config_lock_prevents_probe_collision(self):
        adapter = EveAdapter({'eve_host':'127.0.0.1'})
        device = {**item(), '_raw': {}}
        with adapter.lock(device['uid']):
            self.assertIsNone(adapter.probe(device))


if __name__ == '__main__':
    unittest.main()
