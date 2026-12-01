import json
import tempfile
import unittest
from pathlib import Path

from monitoring.live_monitor import merge_full_snapshot


class SnapshotMergeTests(unittest.TestCase):
    def test_merge_preserves_old_config_and_adds_new_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'Auto_Collect.json'
            path.write_text(json.dumps({'metadata': {}, 'nodes': [
                {'id': 'r1', 'name': 'R1', 'type': 'router',
                 'interfaces': [{'name': 'e0/0', 'ip_address': '10.0.0.1', 'status': 'up'}],
                 'ospf': {'neighbors': [{'router_id': '1.1.1.1'}]}}
            ]}), encoding='utf-8')
            merge_full_snapshot(path, [
                {'name': 'R1', 'type': 'router', 'status': 'down',
                 'interfaces': [{'name': 'e0/0', 'status': 'down'}]},
                {'name': 'R_NEW', 'type': 'router', 'status': 'up', 'interfaces': []},
            ])
            result = json.loads(path.read_text(encoding='utf-8'))
            r1 = next(x for x in result['nodes'] if x['name'] == 'R1')
            self.assertEqual(r1['status'], 'down')
            self.assertEqual(r1['ospf']['neighbors'][0]['router_id'], '1.1.1.1')
            self.assertEqual(r1['interfaces'][0]['ip_address'], '10.0.0.1')
            self.assertIn('R_NEW', {x['name'] for x in result['nodes']})


if __name__ == '__main__':
    unittest.main()
