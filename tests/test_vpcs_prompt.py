"""Replay raw VPCS responses observed on EVE; no network/device access."""
import contextlib
import io
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import nettopoai_auto_collect_json_main as collector
from monitoring.diagnostics import create_diagnostics, close_diagnostics
from monitoring.live_eve import EveAdapter


class ReplayVpcs:
    def __init__(self, reachable=True, with_prompt=True):
        self.reachable = reachable
        self.with_prompt = with_prompt
        self.writes = []
        self.timeouts = []
        self.command = ''

    def __enter__(self): return self
    def __exit__(self, *args): pass
    def read_very_eager(self): return b''

    def write(self, data):
        self.writes.append(data)
        self.command = data.decode('ascii').strip()

    def output(self):
        text = self.command + '\r\n'
        if self.command == 'show ip':
            text += 'NAME : VPCS[1]\r\nIP/MASK : 10.100.18.10/25\r\nGATEWAY : 10.100.18.1\r\n'
        elif self.command.startswith('ping '):
            text += ('84 bytes from 10.100.18.1 icmp_seq=1 ttl=255 time=0.5 ms\r\n' if self.reachable else
                     '10.100.18.1 icmp_seq=1 timeout\r\n10.100.18.1 icmp_seq=2 timeout\r\n')
        return (text + ('\rVPCS> ' if self.with_prompt else '')).encode()

    def read_until(self, pattern, timeout): return self.output()

    def expect(self, patterns, timeout):
        self.timeouts.append(timeout)
        raw = self.output()
        for index, pattern in enumerate(patterns):
            match = re.search(pattern, raw)
            if match:
                return index, match, raw[:match.end()]
        return -1, None, raw


class VpcsPromptTests(unittest.TestCase):
    def test_raw_prompt_forms_match_before_normalization(self):
        for raw in (b'\r\n\rVPCS> ', b'\r\n\rVPCS> \r\n', b'VPC1> ',
                    b'\rVPCS[1]> ', b'\r\rVPC IT>\t'):
            with self.subTest(raw=raw):
                self.assertIsNotNone(re.search(collector.VPCS_PROMPT, raw))
        self.assertIsNone(re.search(collector.VPCS_PROMPT, b'IP/MASK : 10.100.18.10/25\r\n'))

    def test_live_probe_reads_show_ip_and_ping_with_real_carriage_return_prompt(self):
        for reachable in (True, False):
            with self.subTest(reachable=reachable):
                console = ReplayVpcs(reachable)
                adapter = EveAdapter({'eve_host': '127.0.0.1'})
                try:
                    adapter._console = Mock(return_value=console)
                    result = adapter.probe({'uid': 'test:vpc', '_raw': {'template': 'vpcs'}})
                    self.assertTrue(result['reachable'])
                    self.assertEqual(result['ports'], {'eth0': 'up' if reachable else 'down'})
                    self.assertEqual(result['gateway_probe']['status'], 'reachable' if reachable else 'unreachable')
                    self.assertIn(b'show ip\r', console.writes)
                    self.assertIn(b'ping 10.100.18.1 -c 2 -w 1000 -i 200\r', console.writes)
                    self.assertLessEqual(max(console.timeouts), 8)
                finally:
                    adapter.close()

    def test_collector_ping_uses_the_same_raw_prompt_for_both_outcomes(self):
        for reachable in (True, False):
            with self.subTest(reachable=reachable):
                console = ReplayVpcs(reachable)
                with patch.object(collector, 'Telnet', return_value=console):
                    result = collector.vpc_commands('not-contacted', 1234, probe_gateway=True)
                self.assertEqual(result['gateway_probe']['status'], 'reachable' if reachable else 'unreachable')
                self.assertEqual(console.timeouts, [12])
                self.assertIn(b'ping 10.100.18.1 -c 2 -w 1000 -i 200\r\n', console.writes)

    def test_slow_gateway_failure_can_finish_after_old_four_second_limit(self):
        class SlowPing(ReplayVpcs):
            def expect(self, patterns, timeout):
                if self.command.startswith('ping ') and timeout < 5:
                    self.timeouts.append(timeout)
                    return -1, None, self.command.encode() + b'\r\n'
                return super().expect(patterns, timeout)

        console = SlowPing(reachable=False)
        adapter = EveAdapter({'eve_host': '127.0.0.1'})
        try:
            adapter._console = Mock(return_value=console)
            result = adapter.probe({'uid': 'test:vpc', '_raw': {'template': 'vpcs'}})
            self.assertTrue(result['reachable'])
            self.assertEqual(result['gateway_probe']['status'], 'unreachable')
            self.assertEqual(result['ports'], {'eth0': 'down'})
        finally:
            adapter.close()

    def test_incomplete_ping_is_unknown_and_timeout_step_is_file_only(self):
        class IncompletePing(ReplayVpcs):
            def output(self):
                if self.command.startswith('ping '):
                    return (self.command + '\r\n10.100.18.1 icmp_seq=1 timeout\r\n').encode()
                return super().output()

        with tempfile.TemporaryDirectory() as folder:
            logger = create_diagnostics(Path(folder))
            adapter = EveAdapter({'eve_host': '127.0.0.1'}, diagnostics=logger)
            try:
                adapter._console = Mock(return_value=IncompletePing(reachable=False))
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    result = adapter.probe({'uid': 'test:vpc', '_raw': {'template': 'vpcs'}})
                self.assertIsNone(result['reachable'])
                self.assertEqual(result['ports'], {})
                self.assertNotIn('gateway_probe', result)
                self.assertEqual(out.getvalue(), '')
                self.assertEqual(err.getvalue(), '')
                text = (Path(folder)/'json/live_diagnostics.log').read_text(encoding='utf-8')
                self.assertIn('test:vpc', text)
                self.assertIn('while reading ping 10.100.18.1 -c 2 -w 1000 -i 200', text)
            finally:
                adapter.close()
                close_diagnostics(logger)

    def test_timeout_before_ping_records_the_actual_step(self):
        class MissingShowIpPrompt(ReplayVpcs):
            def output(self):
                if self.command == 'show ip':
                    return b'show ip\r\nNAME : VPC3\r\n'
                return super().output()

        logger = Mock()
        adapter = EveAdapter({'eve_host': '127.0.0.1'}, diagnostics=logger)
        try:
            adapter._console = Mock(return_value=MissingShowIpPrompt())
            result = adapter.probe({'uid': 'test:vpc', '_raw': {'template': 'vpcs'}})
            self.assertIsNone(result['reachable'])
            logger.warning.assert_called_once_with(
                '[PROBE] CLI timeout for UID %s while reading %s', 'test:vpc', 'show ip')
        finally:
            adapter.close()

    def test_live_probe_with_no_prompt_still_reports_missing_evidence(self):
        adapter = EveAdapter({'eve_host': '127.0.0.1'})
        try:
            adapter._console = Mock(return_value=ReplayVpcs(with_prompt=False))
            result = adapter.probe({'uid': 'test:vpc', '_raw': {'template': 'vpcs'}})
            self.assertIsNone(result['reachable'])
            self.assertEqual(result['ports'], {})
            self.assertIn('TimeoutError', result['reason'])
        finally:
            adapter.close()


if __name__ == '__main__':
    unittest.main()
