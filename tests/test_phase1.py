#!/usr/bin/env python3
"""Offline regression tests for current NetTopoAI topology, no EVE-NG access required."""
import copy
import json
import unittest
from pathlib import Path

from comparator.json_compare import compare_json
from comparator.normalizer import interface_id
from rules.rule_engine import NetworkRuleEngine

ROOT=Path(__file__).resolve().parents[1]
BASE=json.loads((ROOT/'json'/'baseline.json').read_text(encoding='utf-8'))

def node(obj,ident):
    return next(n for n in obj['nodes'] if n['id']==ident)

def host(obj,name):
    return next(n for n in node(obj,'end_devices')['hosts'] if n['name']==name)

def iface(n,name):
    return next(i for i in n['interfaces'] if i['name']==name)

def checks_for(actual):
    diff=compare_json(BASE,actual)
    eng=NetworkRuleEngine(ROOT/'rules'/'rules.json')
    report=eng.evaluate(BASE,actual,diff,baseline_name='baseline.json',actual_name='Auto_Collect.json')
    return diff,report

def has_rule(report,id,status,device=None):
    return any(c['rule_id']==id and c['status']==status and (device is None or c['device']==device)
               for c in report['checks'])

class Phase1Test(unittest.TestCase):
    def test_unknown_vpc_is_medium_warning_even_without_cli_config(self):
        baseline = {'nodes': [{'id': 'r1', 'name': 'R1'}]}
        actual = copy.deepcopy(baseline)
        actual['nodes'].append({'id': 'end_devices', 'hosts': [{'name': 'VPC_DEMO', 'status': 'up'}]})
        report = NetworkRuleEngine(ROOT/'rules/rules.json').evaluate(baseline, actual, [],
            baseline_name='baseline.json', actual_name='live_actual.json')
        finding = next(r for r in report['findings'] if r['rule_id'] == 'NET-NODE-002')
        self.assertEqual((finding['device'], finding['severity'], finding['field']), ('VPC_DEMO', 'medium', 'host'))
        self.assertFalse(any(r['device'] == 'end_devices' for r in report['checks'] if r['rule_id'] == 'NET-NODE-002'))

    def test_new_router_remains_informational_for_this_case(self):
        actual = copy.deepcopy(BASE)
        actual['nodes'].append({'id': 'router_demo', 'name': 'Router_DEMO', 'interfaces': []})
        _, report = checks_for(actual)
        self.assertTrue(has_rule(report, 'NET-NODE-002', 'INFO', 'routerdemo'))
        self.assertFalse(any(r['rule_id'] == 'NET-NODE-002' and r['device'] == 'routerdemo' for r in report['findings']))

    def test_known_vpc_alias_is_not_a_stranger(self):
        baseline = {'nodes': [{'id': 'end_devices', 'hosts': [{'name': 'IT'}]}]}
        actual = {'nodes': [{'id': 'end_devices', 'hosts': [{'name': 'VPC_IT'}]}]}
        report = NetworkRuleEngine(ROOT/'rules/rules.json').evaluate(baseline, actual, [],
            baseline_name='baseline.json', actual_name='live_actual.json')
        self.assertFalse(any(r['rule_id'] == 'NET-NODE-002' for r in report['findings']))

    def test_catalog_2000_ids_old_preserved(self):
        import hashlib
        cat=json.loads((ROOT/'rules'/'catalog_2000.json').read_text(encoding='utf-8'))['rules']
        manifest=json.loads((ROOT/'rules'/'manifest_2000.json').read_text(encoding='utf-8'))
        self.assertEqual(len(cat),manifest['catalog_total'])
        old_ids='\n'.join(x['rule_id'] for x in cat[:1000])
        self.assertEqual(hashlib.sha256(old_ids.encode()).hexdigest(),manifest['preserved_original_ids_sha256'])
        self.assertEqual(len({x['rule_id'] for x in cat}),manifest['catalog_total'])
        self.assertFalse(any(x.get('runtime_executable') for x in cat))
    def test_same_json_no_false_fail(self):
        dif,report=checks_for(copy.deepcopy(BASE))
        self.assertEqual(dif,[])
        self.assertEqual(report['summary']['fail'],0)
        manifest=json.loads((ROOT/'rules'/'manifest_2000.json').read_text(encoding='utf-8'))
        self.assertEqual(report['summary']['catalog_rule_specifications'],manifest['catalog_total'])
    def test_unspecified_baseline_is_reviewed_without_assuming_live_baseline_is_unconfigured(self):
        baseline = copy.deepcopy(BASE)
        host(baseline, 'VPC_IT')['ip'] = '0.0.0.0'
        actual = copy.deepcopy(baseline)
        engine = NetworkRuleEngine(ROOT/'rules'/'rules.json')
        report = engine.evaluate(baseline, actual, compare_json(baseline, actual),
                                 baseline_name='test-baseline.json', actual_name='test-actual.json')
        self.assertTrue(has_rule(report,'NET-IP-007','NEEDS_REVIEW','VPC_IT'))
    def test_ignore_mac_timers_roles_and_order(self):
        actual=copy.deepcopy(BASE)
        iface(node(actual,'bo1'),'e0/0')['mac_address']='11:22:33:44:55:66'
        iface(node(actual,'bo1'),'e0/0')['mac_collection_status']='not_observed'
        node(actual,'bo1')['ospf']['neighbors'][0]['dead_time']='00:00:17'
        node(actual,'bo1')['ospf']['neighbors'][0]['state']='FULL/DR'
        node(actual,'bo1')['ospf']['neighbors'][0]['state_simple']='FULL'
        node(actual,'bo1')['interfaces'].reverse()
        actual['nodes'].reverse()
        self.assertEqual(compare_json(BASE,actual),[])
    def test_ipv4_bad_bo1(self):
        actual=copy.deepcopy(BASE);iface(node(actual,'bo1'),'e0/0')['ip_address']='10.100.8.100'
        dif,report=checks_for(actual)
        self.assertTrue(dif)
        self.assertTrue(has_rule(report,'NET-IP-001','FAIL','bo1'))
    def test_subnet_bad_bo2(self):
        actual=copy.deepcopy(BASE);iface(node(actual,'bo2'),'e0/0')['subnet_mask']='255.255.255.0'
        _,report=checks_for(actual)
        self.assertTrue(has_rule(report,'NET-IP-002','FAIL','bo2'))
    def test_shutdown_bo3(self):
        actual=copy.deepcopy(BASE);iface(node(actual,'bo3'),'e0/1').update(status='down',admin_status='down',protocol_status='down')
        _,report=checks_for(actual)
        self.assertTrue(has_rule(report,'NET-IF-001','FAIL','bo3'))
        self.assertTrue(has_rule(report,'NET-IF-004','FAIL','bo3'))
    def test_vlan_change_hs(self):
        actual=copy.deepcopy(BASE);iface(node(actual,'switch_hs'),'e0/1')['vlan']=20
        _,report=checks_for(actual)
        self.assertTrue(has_rule(report,'NET-VLAN-001','FAIL','switch_hs'))
    def test_ospf_neighbor_2way(self):
        actual=copy.deepcopy(BASE)
        neigh=node(actual,'router_center')['ospf']['neighbors'][0]
        neigh.update(state='2WAY/DROTHER',state_simple='2WAY')
        _,report=checks_for(actual)
        self.assertTrue(has_rule(report,'NET-OSPF-005','FAIL','router_center'))
    def test_ospf_missing_partial_not_fail(self):
        actual=copy.deepcopy(BASE)
        ospf=node(actual,'router_center')['ospf']
        ospf['collection_status']='partial'; ospf['neighbors']=None
        _,report=checks_for(actual)
        self.assertTrue(has_rule(report,'NET-OSPF-005','INSUFFICIENT_DATA','router_center'))
        self.assertFalse(has_rule(report,'NET-OSPF-005','FAIL','router_center'))
    def test_ospf_duplicate_router_id(self):
        actual=copy.deepcopy(BASE)
        node(actual,'bo1')['ospf']['router_id']=node(actual,'bo2')['ospf']['router_id']
        _,report=checks_for(actual)
        self.assertTrue(has_rule(report,'NET-OSPF-009','FAIL'))
    def test_route_removed(self):
        actual=copy.deepcopy(BASE)
        node(actual,'core_switch')['static_routes']=node(actual,'core_switch')['static_routes'][1:]
        _,report=checks_for(actual)
        self.assertTrue(has_rule(report,'NET-ROUTE-001','FAIL','core_switch'))
    def test_route_collector_failed_does_not_mean_missing(self):
        actual=copy.deepcopy(BASE)
        core=node(actual,'core_switch')
        core['collection_status']='failed';core['static_routes']=[]
        _,report=checks_for(actual)
        self.assertTrue(has_rule(report,'NET-ROUTE-001','INSUFFICIENT_DATA','core_switch'))
        self.assertFalse(has_rule(report,'NET-ROUTE-001','FAIL','core_switch'))
    def test_nat_translation_mismatch(self):
        actual=copy.deepcopy(BASE)
        node(actual,'fw_internal')['nat_rules']['outbound_rules'][0]['translation']='172.16.20.99'
        _,report=checks_for(actual)
        self.assertTrue(has_rule(report,'NET-NAT-001','FAIL','fw_internal'))
    def test_pat_target_port_bad(self):
        actual=copy.deepcopy(BASE)
        node(actual,'fw_external')['nat_rules']['port_forward_pat'][0]['target_port']=8080
        _,report=checks_for(actual)
        self.assertTrue(has_rule(report,'NET-PAT-001','FAIL','fw_external'))
    def test_firewall_rule_removed(self):
        actual=copy.deepcopy(BASE)
        node(actual,'fw_external')['firewall_rules'].pop(5)
        _,report=checks_for(actual)
        self.assertTrue(has_rule(report,'NET-FW-001','FAIL','fw_external'))
    def test_fw_collector_failed_no_missing_nat_or_fw_false_fail(self):
        actual=copy.deepcopy(BASE)
        fw=node(actual,'fw_external')
        fw['collection_status']='failed'
        fw.pop('nat_rules',None);fw.pop('firewall_rules',None)
        _,report=checks_for(actual)
        self.assertTrue(has_rule(report,'NET-COLL-001','INSUFFICIENT_DATA','fw_external'))
        self.assertFalse(any(c['rule_id'] in ('NET-FW-001','NET-NAT-001','NET-PAT-001') and c['status']=='FAIL'
            and c['device']=='fw_external' for c in report['checks']))
    def test_server_farm_ip_bad(self):
        actual=copy.deepcopy(BASE)
        host(actual,'Server_Farm')['ip']='10.100.0.100'
        _,report=checks_for(actual)
        self.assertTrue(has_rule(report,'NET-IP-003','FAIL','Server_Farm'))
    def test_gateway_wrong_subnet(self):
        actual=copy.deepcopy(BASE)
        host(actual,'VPC1')['gateway']='192.168.1.1'
        _,report=checks_for(actual)
        self.assertTrue(has_rule(report,'NET-IP-010','FAIL','VPC1'))
    def test_baseline_route_needs_review(self):
        _,report=checks_for(copy.deepcopy(BASE))
        self.assertTrue(has_rule(report,'NET-ROUTE-003','NEEDS_REVIEW','router_center'))
    def test_cisco_interface_alias(self):
        self.assertEqual(interface_id('Ethernet0/1'),'e0/1')
        self.assertEqual(interface_id('Et0/1'),'e0/1')
        self.assertEqual(interface_id('FastEthernet0/0'),'fa0/0')
    def test_universal_json_diff_and_secret(self):
        e={'a':1,'x':{'list':[1,2]},'password':'secret'}
        a={'a':2,'x':{'list':[2,1]},'password':'newsecret'}
        dif=compare_json(e,a)
        self.assertEqual(len(dif),1)
        self.assertEqual(dif[0]['path'],'/a')
        self.assertNotIn('secret',str(dif))

if __name__=='__main__': unittest.main()
