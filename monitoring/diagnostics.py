"""Bounded local diagnostics, isolated from terminal/root logging."""
from datetime import datetime, timedelta, timezone
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path


class _FileHandler(RotatingFileHandler):
    def handleError(self, record):
        # A locked/full log file must not interrupt monitoring or print a
        # logging traceback to the demo terminal.
        pass


class _Formatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created, timezone(timedelta(hours=7))).isoformat(timespec='milliseconds')


def create_diagnostics(root=None):
    # Per-monitor ownership avoids global handlers leaking between app runs.
    logger = logging.Logger('toponetai.diagnostics', level=logging.INFO)
    logger.propagate = False
    logger.addHandler(logging.NullHandler())
    if root is not None:
        try:
            path = Path(root) / 'json' / 'live_diagnostics.log'
            path.parent.mkdir(parents=True, exist_ok=True)
            handler = _FileHandler(path, maxBytes=1_048_576, backupCount=2, encoding='utf-8', delay=True)
            handler.setFormatter(_Formatter('%(asctime)s %(levelname)s %(message)s'))
            logger.addHandler(handler)
        except OSError:
            pass
    return logger


def close_diagnostics(logger):
    for handler in list(logger.handlers):
        if isinstance(handler, RotatingFileHandler):
            logger.removeHandler(handler)
            handler.close()
