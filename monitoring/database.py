"""NetTopoAI Incident Monitor: SQLite store (Python 3.12 / stdlib only)."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def loads(value: str | None) -> Any:
    return json.loads(value) if value else None


class IncidentDatabase:
    """Owns schema and query logic. Only the monitor writes to this database."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), timeout=15)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=15000")
        self.db.execute("PRAGMA journal_mode=WAL")
        self._schema()

    def close(self) -> None:
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _schema(self) -> None:
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS scans (
            scan_id TEXT PRIMARY KEY,
            processed_at_utc TEXT NOT NULL,
            source_collected_at_utc TEXT,
            source_generated_at_utc TEXT,
            input_findings INTEGER NOT NULL,
            opened_count INTEGER NOT NULL,
            resolved_count INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS incidents (
            incident_id TEXT PRIMARY KEY,
            incident_key TEXT NOT NULL UNIQUE,
            rule_id TEXT NOT NULL,
            device TEXT NOT NULL,
            field TEXT NOT NULL,
            category TEXT,
            severity TEXT,
            state TEXT NOT NULL CHECK(state IN ('NEW','ONGOING','RESOLVED')),
            expected_json TEXT,
            actual_json TEXT,
            message TEXT,
            recommendation TEXT,
            first_seen_utc TEXT NOT NULL,
            last_seen_utc TEXT NOT NULL,
            resolved_at_utc TEXT,
            occurrence_count INTEGER NOT NULL DEFAULT 0,
            absent_scans INTEGER NOT NULL DEFAULT 0,
            reopen_count INTEGER NOT NULL DEFAULT 0,
            last_scan_id TEXT,
            updated_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_incident_state ON incidents(state);
        CREATE INDEX IF NOT EXISTS idx_incident_device ON incidents(device);
        CREATE TABLE IF NOT EXISTS events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            incident_id TEXT NOT NULL REFERENCES incidents(incident_id),
            scan_id TEXT NOT NULL REFERENCES scans(scan_id),
            event_type TEXT NOT NULL,
            event_at_utc TEXT NOT NULL,
            detail_json TEXT,
            UNIQUE(incident_id, scan_id, event_type)
        );
        CREATE INDEX IF NOT EXISTS idx_event_when ON events(event_at_utc DESC);
        """)
        columns = {r[1] for r in self.db.execute('PRAGMA table_info(incidents)')}
        for name in ('evidence_id', 'evidence_at_utc', 'evidence_source', 'device_uid'):
            if name not in columns:
                self.db.execute('ALTER TABLE incidents ADD COLUMN ' + name + ' TEXT')
        self.db.commit()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def scan_exists(self, scan_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM scans WHERE scan_id=?", (scan_id,)).fetchone() is not None

    def get_by_key(self, key: str) -> dict | None:
        row = self.db.execute("SELECT * FROM incidents WHERE incident_key=?", (key,)).fetchone()
        return dict(row) if row else None

    def active(self) -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM incidents WHERE state != 'RESOLVED' ORDER BY first_seen_utc, incident_key").fetchall()]

    def all_incidents(self, limit: int = 10000) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM incidents ORDER BY CASE state WHEN 'NEW' THEN 0 WHEN 'ONGOING' THEN 1 ELSE 2 END, updated_at_utc DESC LIMIT ?",
            (limit,)).fetchall()
        result = []
        for row in rows:
            incident = dict(row)
            incident["expected"] = loads(incident.pop("expected_json"))
            incident["actual"] = loads(incident.pop("actual_json"))
            if isinstance(incident['actual'], dict) and 'device_uid' in incident['actual']:
                incident['device_uid'] = incident['actual'].get('device_uid')
                incident['mac_address'] = incident['actual'].get('mac_address')
            result.append(incident)
        return result

    def recent_events(self, limit: int = 100) -> list[dict]:
        rows = self.db.execute(
            "SELECT e.*, i.incident_key, i.device, i.field, i.rule_id FROM events e "
            "JOIN incidents i ON e.incident_id=i.incident_id "
            "ORDER BY e.event_id DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for row in rows:
            event = dict(row)
            event["detail"] = loads(event.pop("detail_json"))
            result.append(event)
        return result

    def new_events(self, limit: int = 200) -> list[dict]:
        """Lifecycle openings, independent of the noisy OBSERVED event limit."""
        rows = self.db.execute(
            "SELECT e.*, i.incident_key, i.device, i.field, i.rule_id FROM events e "
            "JOIN incidents i ON e.incident_id=i.incident_id "
            "WHERE e.event_type IN ('NEW', 'REOPENED') "
            "ORDER BY e.event_id DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for row in rows:
            event = dict(row)
            event["detail"] = loads(event.pop("detail_json"))
            result.append(event)
        return result

    def counts(self) -> dict:
        counts = {"NEW": 0, "ONGOING": 0, "RESOLVED": 0}
        for r in self.db.execute("SELECT state, COUNT(*) AS c FROM incidents GROUP BY state"):
            counts[r["state"]] = r["c"]
        counts["open"] = counts["NEW"] + counts["ONGOING"]
        counts["all"] = counts["open"] + counts["RESOLVED"]
        counts["scans_processed"] = self.db.execute("SELECT COUNT(*) FROM scans").fetchone()[0]
        counts["events_logged"] = self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        return counts

    def latest_scan(self) -> dict | None:
        row = self.db.execute("SELECT * FROM scans ORDER BY rowid DESC LIMIT 1").fetchone()
        return dict(row) if row else None
