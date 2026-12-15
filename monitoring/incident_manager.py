"""Pure domain logic for NetTopoAI incident state transitions.

Contract: only FAIL and WARNING create incidents. PASS confirms a recovery.
INSUFFICIENT_DATA / NEEDS_REVIEW / INFO never imply a recovery.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
from datetime import datetime, timezone
from typing import Any

try:
    from .database import IncidentDatabase, dumps
except ImportError:  # Run `python monitoring/monitor.py` from Implement/.
    from database import IncidentDatabase, dumps

ISSUE_STATUSES = {"FAIL", "WARNING"}
UNKNOWN_STATUSES = {"INSUFFICIENT_DATA", "NEEDS_REVIEW", "REVIEW", "UNKNOWN"}
SEVERITY_ORDER = {"critical": 5, "high": 4, "medium": 3, "low": 2, "warning": 1, "info": 0, "none": 0}
EVENT_NOTIFICATIONS = {"NEW", "REOPENED", "RESOLVED", "ESCALATED"}


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def canonical_key(check: dict) -> str:
    # Use Phase-1 stable ID, or reconstruct from the fields shared by PASS/FAIL.
    return str(check.get("incident_key") or ":".join(str(check.get(key) or "") for key in ("rule_id", "device", "field")))


def incident_id(key: str) -> str:
    return "INC-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16].upper()


def scan_id(document: dict) -> str:
    """Stable across restarts/re-reads, changes when Collector's scan changes.

    Ignore generated_at_utc if Collector provided a captured timestamp, so rerunning
    Compare without new observed data does not invent new observation cycles.
    Include findings/checks so a changed baseline/rule set is still a new scan.
    """
    source_time = document.get("actual_collected_at_utc") or document.get("generated_at_utc")
    data = {"source_scan": source_time,
            "baseline_file": document.get("baseline_file"),
            "actual_file": document.get("actual_file"),
            "checks": document.get("checks"),
            "findings": document.get("findings"),
            "insufficient_data": document.get("insufficient_data"),
            "needs_review": document.get("needs_review")}
    return hashlib.sha256(dumps(data).encode("utf-8")).hexdigest()


def deduplicate_issues(document: dict) -> dict[str, dict]:
    checks = (document.get("checks") or []) + (document.get("findings") or [])
    issues: dict[str, dict] = {}
    for check in checks:
        if not isinstance(check, dict) or str(check.get("status", "")).upper() not in ISSUE_STATUSES:
            continue
        key = canonical_key(check)
        if not check.get("rule_id") or not check.get("device") or not check.get("field"):
            continue
        previous = issues.get(key)
        if previous is None or (str(check.get("status")).upper() == "FAIL" and str(previous.get("status")).upper() != "FAIL"):
            issues[key] = check
    return issues


def status_index(document: dict) -> dict[str, set[str]]:
    statuses: dict[str, set[str]] = {}
    for check in document.get("checks") or []:
        if isinstance(check, dict) and check.get("rule_id") and check.get("device") and check.get("field"):
            statuses.setdefault(canonical_key(check), set()).add(str(check.get("status", "")).upper())
    for check in (document.get("insufficient_data") or []) + (document.get("needs_review") or []):
        if isinstance(check, dict) and check.get("rule_id") and check.get("device") and check.get("field"):
            statuses.setdefault(canonical_key(check), set()).add(str(check.get("status", "")).upper())
    return statuses


def device_has_missing_data(document: dict, incident: dict) -> bool:
    """Conservative guard for 'issue disappeared' checks. No fabricated resolution."""
    dev = str(incident["device"])
    field = str(incident["field"])
    category = str(incident.get("category") or "")
    for row in (document.get("insufficient_data") or []) + (document.get("checks") or []):
        if not isinstance(row, dict) or str(row.get("status", "")).upper() != "INSUFFICIENT_DATA":
            continue
        d = str(row.get("device") or "")
        f = str(row.get("field") or "")
        c = str(row.get("category") or "")
        if d == dev and (f == field or f in ("collection_status", "node", "host", "ospf", "nat_rules", "firewall_rules")
                         or field.startswith(f + ".") or f.startswith(field + ".") or c == category):
            return True
    # Extra strict: a device itself having collection_status failed/partial isn't safe.
    # The Phase-1 snapshot has non-observed VPCS status, which is not necessarily
    # a total collection failure; rely on Rule Engine's field-specific INSUFFICIENT_DATA.
    return False


def is_good_ipv4(value: Any) -> bool:
    try:
        ip = ipaddress.IPv4Address(str(value))
        return not ip.is_unspecified
    except (TypeError, ValueError):
        return False


def absence_has_evidence(document: dict, incident: dict) -> bool:
    """Require positive evidence about a device before resolving by absence.

    For warning-only NET-IP-006, check healthy IP evidence from Phase-1 PASS
    checks if available; the baseline VPC_IT may be 0.0.0.0, so also accept
    the latest collector JSON *only through the caller supplied evidence flag*.
    Generic absence is only permitted if some PASS check for the device exists
    and there are no data quality blockers for that device/category.
    """
    dev = str(incident["device"])
    if device_has_missing_data(document, incident):
        return False
    for row in document.get("checks") or []:
        if not isinstance(row, dict) or row.get("device") != dev or row.get("status") != "PASS":
            continue
        return True
    return False


def insert_event(db: IncidentDatabase, iid: str, sid: str, kind: str, at: str, data: dict) -> dict:
    db.db.execute("INSERT OR IGNORE INTO events(incident_id,scan_id,event_type,event_at_utc,detail_json) VALUES(?,?,?,?,?)",
                  (iid, sid, kind, at, dumps(data)))
    return {"incident_id": iid, "event_type": kind, "event_at_utc": at, "detail": data}


def apply_scan(db: IncidentDatabase, document: dict, *, resolve_after: int = 2, at: str | None = None) -> dict:
    if resolve_after < 1:
        raise ValueError("resolve_after phai >= 1")
    at = at or stamp()
    sid = scan_id(document)
    if db.scan_exists(sid):
        return {"processed": False, "reason": "duplicate_scan", "scan_id": sid, "events": [], "notifications": []}

    issues = deduplicate_issues(document)
    statuses = status_index(document)
    events: list[dict] = []
    notifications: list[dict] = []
    resolved_count = 0
    opened_count = 0
    with db.transaction():
        # Insert scan first because events reference scan_id via foreign key.
        db.db.execute("INSERT INTO scans(scan_id,processed_at_utc,source_collected_at_utc,source_generated_at_utc,input_findings,opened_count,resolved_count) VALUES(?,?,?,?,?,?,?)",
                      (sid, at, document.get("actual_collected_at_utc"), document.get("generated_at_utc"), len(issues), 0, 0))
        for key, row in issues.items():
            iid = incident_id(key)
            old = db.get_by_key(key)
            severity = str(row.get("severity") or "warning").lower()
            fields = (str(row.get("rule_id")), str(row.get("device")), str(row.get("field")),
                      str(row.get("category") or ""), severity,
                      dumps(row.get("expected")), dumps(row.get("actual", row.get("observed"))),
                      str(row.get("message") or ""), str(row.get("recommendation") or ""))
            if old and old['state'] != 'RESOLVED' and row.get('evidence_id') and row['evidence_id'] == old.get('evidence_id') and \
                    old['expected_json'] == fields[5] and old['actual_json'] == fields[6] and old['severity'] == severity:
                continue  # Re-evaluating cached evidence is not a new observation.
            if old is None:
                db.db.execute("""INSERT INTO incidents(
                  incident_id,incident_key,rule_id,device,field,category,severity,state,
                  expected_json,actual_json,message,recommendation,
                  first_seen_utc,last_seen_utc,resolved_at_utc,occurrence_count,
                  absent_scans,reopen_count,last_scan_id,updated_at_utc)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (iid, key, *fields[:5], "NEW", *fields[5:], at, at, None, 1, 0, 0, sid, at))
                kind = "NEW"; opened_count += 1
            else:
                # Confirmed topology disappearance/reappearance is a new
                # detection even if the rules thread missed the absent interval.
                # Scope this to the live unknown-host rule: power/gateway changes
                # and configuration refreshes never generate appearance tokens.
                actual = row.get('actual')
                previous_actual = json.loads(old['actual_json']) if old.get('actual_json') else None
                appearance = actual.get('observation_episode') if isinstance(actual, dict) else None
                previous_appearance = previous_actual.get('observation_episode') if isinstance(previous_actual, dict) else None
                new_appearance = row.get('rule_id') == 'NET-NODE-002' and row.get('field') == 'host' and appearance and appearance != previous_appearance
                reopen = old["state"] == "RESOLVED" or bool(new_appearance)
                kind = "REOPENED" if reopen else ("ONGOING" if old["state"] == "NEW" else "OBSERVED")
                new_state = "NEW" if reopen else "ONGOING"
                db.db.execute("""UPDATE incidents SET rule_id=?,device=?,field=?,category=?,severity=?,state=?,
                    expected_json=?,actual_json=?,message=?,recommendation=?,
                    last_seen_utc=?,resolved_at_utc=NULL,occurrence_count=occurrence_count+1,
                    absent_scans=0,reopen_count=reopen_count+?,last_scan_id=?,updated_at_utc=?
                    WHERE incident_key=?""",
                    (*fields[:5], new_state, *fields[5:], at, 1 if reopen else 0, sid, at, key))
                if reopen: opened_count += 1
            db.db.execute('UPDATE incidents SET evidence_id=?,evidence_at_utc=?,evidence_source=?,device_uid=? WHERE incident_key=?',
                (row.get('evidence_id'), row.get('evidence_at_utc'), row.get('evidence_source'), row.get('device_uid'), key))
            event = insert_event(db, iid, sid, kind, at,
                                 {"status": str(row.get("status")), "severity": severity,
                                  "device": str(row.get("device")), "field": str(row.get("field")),
                                  "device_uid": row.get('device_uid'), "mac_address": row.get('mac_address'),
                                  "evidence_id": row.get('evidence_id'), "evidence_at_utc": row.get('evidence_at_utc'),
                                  "message": str(row.get("message") or "")})
            events.append(event)
            if kind in EVENT_NOTIFICATIONS: notifications.append(event)
            if old and old["state"] != "RESOLVED" and (
                SEVERITY_ORDER.get(severity, 0) > SEVERITY_ORDER.get(str(old.get("severity") or "").lower(), 0)):
                escalated = insert_event(db, iid, sid, "ESCALATED", at,
                                         {"from": old["severity"], "to": severity})
                events.append(escalated); notifications.append(escalated)

        for old in db.active():
            key = old["incident_key"]
            if key in issues:
                continue
            seen = statuses.get(key, set())
            # Any INSUFFICIENT/REVIEW for this exact rule prevents recovery.
            if seen & UNKNOWN_STATUSES:
                db.db.execute("UPDATE incidents SET absent_scans=0 WHERE incident_key=?", (key,))
                continue
            if seen and seen != {"PASS"}:
                db.db.execute("UPDATE incidents SET absent_scans=0 WHERE incident_key=?", (key,))
                continue
            if "PASS" in seen:
                recovered = True  # Positive evidence for the very same rule/field.
                reason = "matching_PASS"
            elif old["rule_id"] == "NET-VPC-001":
                continue
            elif document.get('evidence_managed'):
                continue  # Live recovery requires a PASS for this exact rule.
            elif absence_has_evidence(document, old):
                count = old["absent_scans"] + 1
                if count < resolve_after:
                    db.db.execute("UPDATE incidents SET absent_scans=? WHERE incident_key=?", (count, key))
                    continue
                recovered = True
                reason = "absent_in_healthy_snapshots"
            else:
                db.db.execute("UPDATE incidents SET absent_scans=0 WHERE incident_key=?", (key,))
                continue
            if recovered:
                db.db.execute("UPDATE incidents SET state='RESOLVED',resolved_at_utc=?,absent_scans=0,updated_at_utc=?,last_scan_id=? WHERE incident_key=?",
                              (at, at, sid, key))
                proof = next((r for r in document.get('checks', []) if canonical_key(r) == key and r.get('status') == 'PASS' and r.get('evidence_id')), None)
                if proof:
                    db.db.execute('UPDATE incidents SET evidence_id=?,evidence_at_utc=?,evidence_source=? WHERE incident_key=?',
                        (proof['evidence_id'], proof.get('evidence_at_utc'), proof.get('evidence_source'), key))
                event = insert_event(db, old["incident_id"], sid, "RESOLVED", at, {"reason": reason})
                events.append(event); notifications.append(event)
                resolved_count += 1

        db.db.execute("UPDATE scans SET opened_count=?,resolved_count=? WHERE scan_id=?",
                      (opened_count, resolved_count, sid))
    return {"processed": True, "scan_id": sid, "opened": opened_count,
            "resolved": resolved_count, "events": events, "notifications": notifications}
