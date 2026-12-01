"""Known host aliases must not hide changes to the peer or physical port."""
import copy
from pathlib import Path
import unittest

from comparator.json_compare import compare_json
from comparator.normalizer import connection_id, node_id
from rules.rule_engine import NetworkRuleEngine

PROJECT = Path(__file__).resolve().parents[1]


class TopologyAliasTests(unittest.TestCase):
    def test_known_short_names_match_vpc_names(self):
        for short in ('IT', 'KT', 'GUESS'):
            self.assertEqual(node_id(short), node_id('VPC_' + short))
            self.assertEqual(connection_id(short + ' (eth0)'), connection_id('VPC_' + short + ' (eth0)'))

    def test_real_peer_and_port_changes_remain_different(self):
        self.assertNotEqual(connection_id('IT (eth0)'), connection_id('VPC_IT (eth1)'))
        self.assertNotEqual(connection_id('IT (eth0)'), connection_id('VPC_KT (eth0)'))
        self.assertNotEqual(connection_id('MyRouter (Ethernet0/0)'), connection_id('OtherRouter (Ethernet0/0)'))
        self.assertNotEqual(connection_id('R1 (FastEthernet0/0)'), connection_id('R1 (Ethernet0/0)'))

    def test_aliases_are_normalized_for_both_diff_and_rule_engine(self):
        baseline = {'nodes': [{'id': 'switch_hs', 'name': 'HS', 'interfaces': [
            {'name': f'e0/{index}', 'connected_to': name + ' (eth0)'}
            for index, name in enumerate(('IT', 'KT', 'GUESS'), 1)
        ]}]}
        actual = copy.deepcopy(baseline)
        for port in actual['nodes'][0]['interfaces']:
            port['connected_to'] = 'VPC_' + port['connected_to']
        self.assertEqual(compare_json(baseline, actual), [])
        engine = NetworkRuleEngine(PROJECT / 'rules/rules.json')
        report = engine.evaluate(baseline, actual, [], baseline_name='baseline', actual_name='live')
        checks = [row for row in report['checks'] if row['rule_id'] == 'NET-IF-002']
        self.assertEqual(len(checks), 3)
        self.assertTrue(all(row['status'] == 'PASS' for row in checks))
        actual['nodes'][0]['interfaces'][0]['connected_to'] = 'VPC_IT (eth1)'
        report = engine.evaluate(baseline, actual, compare_json(baseline, actual), baseline_name='baseline', actual_name='live')
        self.assertTrue(any(row['rule_id'] == 'NET-IF-002' and row['status'] == 'FAIL' for row in report['checks']))


if __name__ == '__main__':
    unittest.main()
