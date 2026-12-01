"""Tests for the dashboard's Grounded RAG + LLM Chatbot (Phase 2C)."""
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dashboard.chat_preview import answer_preview, answer_rag_detailed, clean_query, find_device
from dashboard.rag_engine import get_rag_index


def stub():
    return {
        'actual': {'metadata': {'collected_at_utc': datetime.now(timezone.utc).isoformat()}},
        'devices': [
            {'id':'bo1','name':'BO1','type':'router','status':'up',
             'interfaces':[{'name':'e0/0','ip_address':'10.100.8.100'}],
             'ospf':{'collection_status':'ok','process_id':1,'router_id':'2.2.2.2',
                     'neighbors':[{'router_id':'1.1.1.1','state':'FULL/BDR','state_simple':'FULL'}]}},
            {'id':'core_switch','name':'Core_Switch','type':'l3_switch','status':'up'},
            {'id':'end_devices','name':'VPC_IT','type':'host','status':'not_observed','ip':'0.0.0.0'},
        ],
        'findings': {'findings':[{'device':'BO1','rule_id':'NET-IP-001','field':'ip_address',
                                  'expected':'10.100.8.1','actual':'10.100.8.100',
                                  'message':'IP mismatch','status':'FAIL'}],
                     'needs_review':[{'device':'VPC_IT','rule_id':'NET-IP-007','field':'ip',
                                      'expected':'0.0.0.0','actual':'0.0.0.0',
                                      'message':'Baseline host chua co gia tri ip hop le; can chot thiet ke'}]},
        'incidents': {'incidents':[{'device':'BO1','rule_id':'NET-IP-001','field':'ip_address',
                                    'expected':'10.100.8.1','actual':'10.100.8.100',
                                    'message':'IP mismatch','state':'ONGOING','severity':'high'}]},
        'health': {'state':'FRESH','reason':'new snapshot'},
        'pipeline': {'compare_current': True, 'monitor_current': True},
        'root': ROOT,
    }


class PreviewTests(unittest.TestCase):
    def test_unicode_normalization(self):
        self.assertEqual(clean_query('Cảnh báo nào?'), 'canh bao nao?')
        self.assertEqual(clean_query('Đồng bộ dữ liệu'), 'dong bo du lieu')

    def test_device_recognition(self):
        self.assertEqual(find_device('Tại sao BO1 sai IP?',stub()['devices'])['name'],'BO1')
        self.assertEqual(find_device('tình trạng Core_Switch',stub()['devices'])['name'],'Core_Switch')
        self.assertIsNone(find_device('sự cố?', stub()['devices']))

    def test_grounded_known_ip_incident(self):
        answer=answer_preview('Tại sao BO1 mất kết nối và sửa thế nào?',stub())
        self.assertIn('BO1',answer)
        self.assertIn('NET-IP-001',answer)
        self.assertIn('IP mismatch',answer)
        self.assertIn('Expected/Actual',answer)
        self.assertIn('catalog_2000_rag.jsonl',answer)

    def test_no_invented_incidents(self):
        data=stub();data['findings']={'findings':[]};data['incidents']={'incidents':[]}
        answer=answer_preview('BO1 có lỗi không?',data)
        self.assertIn('Chưa có finding',answer)
        self.assertNotIn('NET-IP-001',answer)

    def test_summary_preserves_unknown(self):
        answer=answer_preview('Tổng quan bao nhiêu thiết bị?',stub())
        self.assertIn('3 thiết bị',answer)
        self.assertIn('1 UNKNOWN',answer)
        self.assertIn('UNKNOWN không có nghĩa là DOWN',answer)

    def test_ospf_only_from_observed(self):
        answer=answer_preview('BO1 OSPF có gì?',stub())
        self.assertIn('1.1.1.1',answer)
        self.assertIn('FULL/BDR',answer)

    def test_warnings_list_from_live_data(self):
        answer=answer_preview('Có cảnh báo nào?',stub())
        self.assertIn('NET-IP-001',answer)

    def test_stale_data_notice(self):
        data=stub();data['health']={'state':'STALE','reason':'old snapshot'}
        answer=answer_preview('BO1 bị sao?',data)
        self.assertIn('STALE',answer)

    def test_missing_collector_snapshot(self):
        data=stub();data['actual']=None
        answer=answer_preview('Cảnh báo?',data)
        self.assertIn('huuhieu.json',answer)

    def test_unknown_question_not_fake_llm(self):
        answer=answer_preview('Bạn biết tôi là ai?',stub(), use_llm=False)
        self.assertIn('chưa kết nối LLM/RAG',answer)

    def test_rag_catalog_2000_indexed(self):
        rag = get_rag_index(ROOT)
        self.assertEqual(rag.total_rules, 5000)
        self.assertEqual(rag.total_runtime_families, 46)

    def test_rag_explicit_rule_id_lookup(self):
        detail = answer_rag_detailed('Chi tiết rule NTA-INV-005 là gì?', stub(), use_llm=False)
        self.assertIn('NTA-INV-005', detail['answer'])
        self.assertIn('BO1', detail['answer'])
        self.assertTrue(any(h['rule_id'] == 'NTA-INV-005' for h in detail['rag_hits']))

    def test_rag_runtime_adapter_linked_to_device_incident(self):
        detail = answer_rag_detailed('Tại sao BO1 sai IP và cách khắc phục?', stub(), use_llm=False)
        self.assertTrue(len(detail['rag_hits']) >= 1)
        self.assertTrue(any(h.get('runtime_adapter') == 'NET-IP-001' for h in detail['rag_hits']))

    def test_rag_needs_review_baseline_lookup(self):
        answer = answer_preview('VPC_IT bị sao?', stub(), use_llm=False)
        self.assertIn('VPC_IT', answer)
        self.assertIn('NEEDS_REVIEW', answer)


if __name__ == '__main__':
    unittest.main()
