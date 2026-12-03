"""NetTopoAI Incident Monitor deterministic offline tests. No EVE-NG required."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))

from monitoring.database import IncidentDatabase
from monitoring.incident_manager import apply_scan, incident_id, scan_id
from monitoring.monitor import process_file, freshness

RULE = 'NET-IP-001'
FIELD = 'interfaces.e0/0.ip_address'
KEY = f'{RULE}:BO1:{FIELD}'


def iso_offset(offset: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=offset)).isoformat(timespec='microseconds')


def doc(status: str = 'FAIL', offset: int = 0, actual: str = '10.100.8.100') -> dict:
    checks = [{'rule_id': 'NET-NODE-001', 'device': 'BO1', 'field': 'node',
               'status': 'PASS', 'message': 'Node observed', 'category': 'topology'}]
    finding = {'rule_id': RULE, 'device': 'BO1', 'field': FIELD, 'status': status,
               'severity': 'high', 'category': 'ip', 'expected': '10.100.8.1',
               'actual': actual, 'message': 'IP mismatch', 'incident_key': KEY}
    if status != 'ABSENT': checks.append(finding)
    return {'schema': 'nettopoai.findings.v1', 'generated_at_utc': iso_offset(0),
            'actual_collected_at_utc': iso_offset(offset), 'actual_file': 'json/Auto_Collect.json',
            'baseline_file': 'json/baseline.json',
            'checks': checks, 'findings': [finding] if status in ('FAIL', 'WARNING') else [],
            'insufficient_data': [finding] if status == 'INSUFFICIENT_DATA' else [],
            'needs_review': [finding] if status == 'NEEDS_REVIEW' else []}


class TestIncidentMonitor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.inpath = self.base/'findings.json'
        self.outpath = self.base/'incidents.json'
        self.dbpath = self.base/'incidents.db'
        self.db = IncidentDatabase(self.dbpath)
        self.addCleanup(self.db.close)

    def feed(self, obj, **kw):
        self.inpath.write_text(json.dumps(obj, ensure_ascii=False), encoding='utf-8')
        return process_file(self.db, self.inpath, self.outpath, **kw)

    def state(self):
        return self.db.get_by_key(KEY)

    def test_01_new_is_single_incident(self):
        result = self.feed(doc('FAIL'))
        self.assertTrue(result['result']['processed'])
        self.assertEqual(self.state()['state'], 'NEW')
        self.assertEqual(self.state()['incident_id'], incident_id(KEY))
        self.assertEqual(len(result['result']['notifications']), 1)
        self.assertEqual(self.db.counts()['open'], 1)
        saved = json.loads(self.outpath.read_text(encoding='utf-8'))
        self.assertEqual(saved['schema'], 'nettopoai.incidents.v1')
        self.assertEqual(saved['incidents'][0]['actual'], '10.100.8.100')

    def test_02_duplicate_scan_does_not_send_notifications(self):
        d=doc('FAIL')
        self.feed(d)
        again=self.feed(d)
        self.assertFalse(again['result']['processed'])
        self.assertEqual(self.state()['occurrence_count'], 1)
        self.assertEqual(self.db.counts()['events_logged'], 1)
        self.assertEqual(json.loads(self.outpath.read_text())['notifications'], [])

    def test_new_detection_history_survives_many_ongoing_observations(self):
        self.feed(doc('FAIL', -3))
        for _ in range(105):
            self.feed(doc('FAIL', -2))
        self.assertEqual(self.state()['state'], 'ONGOING')
        self.assertFalse(any(event['event_type'] == 'NEW' for event in self.db.recent_events()))
        openings = self.db.new_events()
        self.assertEqual([event['event_type'] for event in openings], ['NEW'])
        self.assertEqual(openings[0]['device'], 'BO1')

    def test_03_ongoing_then_resolved_on_pass(self):
        self.feed(doc('FAIL',-3))
        next_result=self.feed(doc('FAIL',-2))
        self.assertEqual(self.state()['state'], 'ONGOING')
        self.assertEqual(self.state()['occurrence_count'], 2)
        self.assertEqual(next_result['result']['notifications'], [])
        recovered=self.feed(doc('PASS',-1,actual='10.100.8.1'))
        self.assertEqual(self.state()['state'], 'RESOLVED')
        self.assertEqual(recovered['result']['notifications'][0]['event_type'], 'RESOLVED')
        self.assertIsNotNone(self.state()['resolved_at_utc'])

    def test_04_reopen_same_id(self):
        self.feed(doc('FAIL',-3))
        self.feed(doc('PASS',-2))
        reopened=self.feed(doc('FAIL',-1))
        self.assertEqual(self.state()['state'], 'NEW')
        self.assertEqual(self.state()['reopen_count'], 1)
        self.assertEqual(self.db.counts()['all'], 1)
        self.assertEqual(reopened['result']['notifications'][0]['event_type'], 'REOPENED')

    def test_05_insufficient_data_cannot_resolve(self):
        self.feed(doc('FAIL',-2))
        self.feed(doc('INSUFFICIENT_DATA',-1))
        self.assertEqual(self.state()['state'], 'NEW')
        self.assertEqual(self.db.counts()['RESOLVED'], 0)

    def test_06_absent_issue_needs_two_good_snapshots(self):
        self.feed(doc('FAIL',-3))
        self.feed(doc('ABSENT',-2))
        self.assertEqual(self.state()['state'], 'NEW')
        self.assertEqual(self.state()['absent_scans'], 1)
        out=self.feed(doc('ABSENT',-1))
        self.assertEqual(self.state()['state'], 'RESOLVED')
        self.assertEqual(out['result']['notifications'][0]['detail']['reason'], 'absent_in_healthy_snapshots')

    def test_07_bad_or_outdated_file_does_not_resolve(self):
        self.feed(doc('FAIL',-2))
        old = doc('PASS',-100)
        result=self.feed(old, max_age_minutes=15)
        self.assertEqual(result['health']['state'], 'STALE')
        self.assertEqual(self.state()['state'], 'NEW')
        self.inpath.write_text('{not valid json', encoding='utf-8')
        result=process_file(self.db,self.inpath,self.outpath)
        self.assertEqual(result['health']['state'], 'ERROR')
        self.assertEqual(self.state()['state'], 'NEW')

    def test_08_reviews_are_not_new_incidents(self):
        d=doc('NEEDS_REVIEW')
        self.feed(d)
        self.assertEqual(self.db.counts()['open'], 0)
        self.assertEqual(self.db.counts()['events_logged'], 0)

    def test_09_changed_ip_same_key(self):
        self.feed(doc('FAIL',-2,actual='10.100.8.100'))
        self.feed(doc('FAIL',-1,actual='10.100.8.101'))
        self.assertEqual(self.db.counts()['all'], 1)
        self.assertEqual(self.state()['state'], 'ONGOING')
        self.assertEqual(json.loads(self.state()['actual_json']), '10.100.8.101')

    def test_10_persistent_after_restart(self):
        d=doc('FAIL')
        self.feed(d)
        self.db.close()
        self.db = IncidentDatabase(self.dbpath)
        self.addCleanup(self.db.close)
        again=self.feed(d)
        self.assertFalse(again['result']['processed'])
        self.assertEqual(self.db.counts()['events_logged'], 1)

    def test_11_stale_demo_override_explicit(self):
        d=doc('FAIL',-120)
        self.assertFalse(freshness(d, max_age_minutes=20)['safe_to_process'])
        v=self.feed(d,allow_stale=True)
        self.assertTrue(v['result']['processed'])
        self.assertEqual(v['health']['state'], 'STALE_OVERRIDE')

    def test_12_future_clock_skew_blocks(self):
        d=doc('FAIL',100)
        self.assertEqual(freshness(d)['state'],'CLOCK_SKEW')
        self.assertFalse(freshness(d,allow_stale=True)['safe_to_process'])

    def test_13_missing_evidence_no_auto_recovery(self):
        self.feed(doc('FAIL',-2))
        d=doc('ABSENT',-1)
        d['checks']=[]  # no device PASS and no equivalent field observation
        self.feed(d)
        self.assertEqual(self.state()['state'],'NEW')

    def test_14_severity_escalation_only_once(self):
        warn=doc('WARNING',-2); warn['findings'][0]['severity']='low';warn['checks'][1]['severity']='low'
        self.feed(warn)
        critical=doc('FAIL',-1); critical['findings'][0]['severity']='critical';critical['checks'][1]['severity']='critical'
        result=self.feed(critical)
        self.assertIn('ESCALATED',[v['event_type'] for v in result['result']['notifications']])
        repeat=self.feed(critical)
        self.assertFalse(repeat['result']['processed'])
        self.assertEqual(self.state()['severity'],'critical')


if __name__ == '__main__':
    unittest.main(verbosity=2)
