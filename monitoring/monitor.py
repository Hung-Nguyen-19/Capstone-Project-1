#!/usr/bin/env python3
r"""NetTopoAI Phase 2 / Incident Monitor.

From Implement/ (Windows Python 3.12):
  py -3.12 .\monitoring\monitor.py --watch --interval 5
  py -3.12 .\monitoring\monitor.py --once --allow-stale  # offline demo only

Input : json/findings.json from current Phase 1 (5000-entry catalog engine)
Output: json/incidents.json; json/incidents.db (persistent history)
No dependencies beyond Python stdlib; never connects to devices.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import sqlite3
from pathlib import Path
import sys
import time
from typing import Any

try:
    from .database import IncidentDatabase
    from .incident_manager import apply_scan
except ImportError:  # Allows direct `py monitoring/monitor.py`.
    from database import IncidentDatabase
    from incident_manager import apply_scan

ROOT = Path(__file__).resolve().parents[1]


def resolve(value: str) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else ROOT / path


def json_atomic(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    with temp.open('w', encoding='utf-8') as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2)
        handle.write('\n')
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        v = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v.astimezone(timezone.utc)
    except ValueError:
        return None


def read_document(path: Path) -> dict:
    with path.open('r', encoding='utf-8-sig') as handle:
        obj = json.load(handle)
    if not isinstance(obj, dict):
        raise ValueError('findings.json phai la JSON object')
    if obj.get('schema') != 'nettopoai.findings.v1':
        raise ValueError('Sai schema findings.json: can nettopoai.findings.v1 (Giai doan 1 - 5000 catalog scenarios)')
    if not isinstance(obj.get('checks'), list) or not isinstance(obj.get('findings'), list):
        raise ValueError('findings.json phai chua checks[] va findings[]')
    if not all(isinstance(row, dict) for row in obj['checks'] + obj['findings']):
        raise ValueError('checks[]/findings[] chua ban ghi khong hop le')
    for key in ('insufficient_data', 'needs_review'):
        if not isinstance(obj.get(key, []), list):
            raise ValueError(key + ' phai la mang []')
    return obj


def freshness(doc: dict, *, max_age_minutes: float = 20,
              allow_stale: bool = False, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    captured = parse_utc(doc.get('actual_collected_at_utc'))
    generated = parse_utc(doc.get('generated_at_utc'))
    if captured is None or generated is None:
        return {"state": "UNVERIFIED", "safe_to_process": False,
                "reason": "Khong co timestamp collected/generated hop le; khong ket luan su co da het",
                "actual_collected_at_utc": doc.get('actual_collected_at_utc')}
    age = (now - captured).total_seconds()
    result = {"state": "HEALTHY", "safe_to_process": True,
              "actual_collected_at_utc": doc.get('actual_collected_at_utc'),
              "generated_at_utc": doc.get('generated_at_utc'),
              "source_age_seconds": round(age)}
    if age < -120 or (generated - now).total_seconds() > 120:
        result.update(state="CLOCK_SKEW", safe_to_process=False,
                      reason="Thoi gian Collector/Compare nam trong tuong lai, can kiem tra dong ho")
    elif max_age_minutes > 0 and age > max_age_minutes * 60:
        result.update(state="STALE", safe_to_process=False,
                      reason=f"Snapshot qua {max_age_minutes:g} phut, khong tao/giai quyet incident moi")
    if allow_stale and result['state'] == 'STALE':
        result.update(state='STALE_OVERRIDE', safe_to_process=True,
                      reason='Che do demo: cho phep doc snapshot cu (--allow-stale); KHONG dung de giam sat production')
    return result


def make_view(db: IncidentDatabase, *, health: dict, result: dict | None,
              document: dict | None, db_path: Path, input_path: Path) -> dict:
    last = db.latest_scan()
    summary = db.counts()
    return {
        "schema": "nettopoai.incidents.v1",
        "monitor": {"state": health['state'], "reason": health.get('reason'),
                    "source_age_seconds": health.get('source_age_seconds'),
                    "source_collected_at_utc": health.get('actual_collected_at_utc'),
                    "safe_to_process": health.get('safe_to_process', False),
                    "last_processed_scan_id": last['scan_id'] if last else None,
                    "last_processed_at_utc": last['processed_at_utc'] if last else None,
                    "input_file": str(input_path), "database_file": str(db_path)},
        "summary": summary,
        "current_findings": len((document or {}).get('findings') or []),
        "current_data_gaps": len((document or {}).get('insufficient_data') or []),
        "current_baseline_reviews": len((document or {}).get('needs_review') or []),
        "incidents": db.all_incidents(),
        "recent_events": db.recent_events(),
        "new_events": db.new_events(),
        # These ONLY contain changes in this processing cycle; no spam each 5 seconds.
        "notifications": (result or {}).get('notifications', []),
    }


def process_file(db: IncidentDatabase, input_path: Path, output_path: Path, *,
                 max_age_minutes: float = 20, allow_stale: bool = False,
                 resolve_after: int = 2, force_write: bool = False) -> dict:
    doc: dict | None = None
    result: dict | None = None
    try:
        doc = read_document(input_path)
        health = freshness(doc, max_age_minutes=max_age_minutes, allow_stale=allow_stale)
        if health['safe_to_process']:
            result = apply_scan(db, doc, resolve_after=resolve_after)
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        health = {"state": "ERROR", "safe_to_process": False,
                  "reason": f"{type(exc).__name__}: {exc}"}
    view = make_view(db, health=health, result=result, document=doc,
                     db_path=db.path, input_path=input_path)
    # Avoid rewriting if not new scan or health state unchanged (except transient notifications).
    write = force_write or bool(result and result.get('processed'))
    if not write:
        try:
            prior = json.loads(output_path.read_text(encoding='utf-8'))
            if isinstance(prior, dict):
                old_monitor = prior.get('monitor') or {}
                monitor = view['monitor']
                # Do not rewrite each 5 seconds merely because source_age_seconds advanced.
                significant = ('state', 'reason', 'safe_to_process', 'last_processed_scan_id')
                write = any(old_monitor.get(k) != monitor.get(k) for k in significant)
                write = write or prior.get('notifications') != []
            else:
                write = True
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            write = True
    if write:
        json_atomic(output_path, view)
    return {"health": health, "result": result, "written": write, "summary": view['summary']}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='NetTopoAI Incident Monitor: NEW / ONGOING / RESOLVED + SQLite history')
    parser.add_argument('--input', default='json/findings.json', help='Findings do run_compare.py tao')
    parser.add_argument('--output', default='json/incidents.json', help='Incident JSON cho Dashboard/Chatbot')
    parser.add_argument('--db', default='json/incidents.db', help='SQLite luu lich su')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--watch', action='store_true', help='Theo doi lien tuc 5 giay/lan')
    group.add_argument('--once', action='store_true', help='Chay 1 lan (mac dinh)')
    parser.add_argument('--interval', type=float, default=5, help='Giay/lan khi --watch (mac dinh 5)')
    parser.add_argument('--max-age-minutes', type=float, default=20,
                        help='Nguong snapshot cu; 0 de tat kiem tra (KHONG khuyen nghi)')
    parser.add_argument('--resolve-after', type=int, default=2,
                        help='So snapshot khoe lien tiep de giai quyet loi chi duoc phat ra khi bat thuong')
    parser.add_argument('--allow-stale', action='store_true',
                        help='CHI DE TEST: Xu ly snapshot cu; khong dung production')
    args = parser.parse_args(argv)
    if args.interval <= 0: parser.error('--interval phai > 0')
    if args.max_age_minutes < 0: parser.error('--max-age-minutes phai >= 0')
    if args.resolve_after < 1: parser.error('--resolve-after phai >= 1')
    input_path, output_path, db_path = resolve(args.input), resolve(args.output), resolve(args.db)
    if input_path.resolve() == output_path.resolve(): parser.error('--input va --output khong duoc giong nhau')
    try:
        with IncidentDatabase(db_path) as db:
            print('[MONITOR] input:', input_path, '| DB:', db_path, '| output:', output_path, flush=True)
            previous_status = None
            while True:
                tick = process_file(db, input_path, output_path,
                                    max_age_minutes=args.max_age_minutes,
                                    allow_stale=args.allow_stale,
                                    resolve_after=args.resolve_after,
                                    force_write=previous_status is None)
                result = tick['result'] or {}
                h = tick['health']
                if result.get('processed'):
                    s = tick['summary']
                    print(f"[SCAN] NEW={s['NEW']} ONGOING={s['ONGOING']} RESOLVED={s['RESOLVED']} | open={s['open']}",flush=True)
                    for event in result.get('notifications') or []:
                        print(f"  [NOTIFY:{event['event_type']}] {event['incident_id']} {event['detail']}",flush=True)
                if previous_status != h['state']:
                    print(f"[HEALTH] {h['state']}: {h.get('reason') or 'Du lieu co the xu ly'}",flush=True)
                previous_status = h['state']
                if not args.watch: return 0 if h.get('safe_to_process') else 2
                time.sleep(args.interval)
    except KeyboardInterrupt:
        print('\n[MONITOR] Da dung.',flush=True)
        return 0
    except sqlite3.Error as ex:  # Guard database write failures.
        print(f'[MONITOR DB ERROR] {ex}',file=sys.stderr)
        return 3
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
