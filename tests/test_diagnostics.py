"""Diagnostic files stay bounded and never add demo-terminal output."""
import contextlib
import io
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from monitoring.diagnostics import create_diagnostics, close_diagnostics


class DiagnosticsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.logger = create_diagnostics(self.root)
        self.addCleanup(close_diagnostics, self.logger)

    def test_messages_go_to_file_with_timezone_not_stdout_stderr_or_root_logger(self):
        out, err, root_messages = io.StringIO(), io.StringIO(), []
        class RootHandler(logging.Handler):
            def emit(self, record):
                root_messages.append(record.getMessage())
        handler = RootHandler()
        logging.getLogger().addHandler(handler)
        self.addCleanup(logging.getLogger().removeHandler, handler)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.logger.info('[TOPO] Early inventory sync finished: 19 nodes')
            self.logger.warning('[EVE-AUTH] Request /nodes rejected (HTTP 412)')
        text = (self.root/'json/live_diagnostics.log').read_text(encoding='utf-8')
        self.assertIn('19 nodes', text)
        self.assertIn('HTTP 412', text)
        self.assertIn('+07:00', text)
        self.assertEqual(out.getvalue(), '')
        self.assertEqual(err.getvalue(), '')
        self.assertEqual(root_messages, [])

    def test_rotation_keeps_only_current_file_and_two_backups(self):
        for handler in self.logger.handlers:
            if hasattr(handler, 'maxBytes'):
                handler.maxBytes = 160
        for i in range(20):
            self.logger.info('[TOPO] Inventory diagnostic number %s', i)
        files = sorted(p.name for p in (self.root/'json').glob('live_diagnostics.log*'))
        self.assertEqual(files, ['live_diagnostics.log', 'live_diagnostics.log.1', 'live_diagnostics.log.2'])
        self.assertIn('number 19', (self.root/'json/live_diagnostics.log').read_text(encoding='utf-8'))

    def test_log_open_failure_does_not_interrupt_monitoring_or_print_traceback(self):
        err = io.StringIO()
        with patch('logging.FileHandler._open', side_effect=PermissionError('log locked')), \
                contextlib.redirect_stderr(err):
            self.logger.warning('[EVE-AUTH] Request rejected')
        self.assertEqual(err.getvalue(), '')


if __name__ == '__main__':
    unittest.main()
