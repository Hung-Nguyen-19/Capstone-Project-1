#!/usr/bin/env python3
"""NetTopoAI Phase 1 - compare fixed baseline against latest Collector JSON.

Windows Python 3.12. Standard library only. Run from Implement:
    py -3.12 run_compare.py
    py -3.12 run_compare.py --watch --interval 5
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import sys
import time
from datetime import datetime, timezone

from comparator.json_compare import compare_json
from rules.rule_engine import NetworkRuleEngine

ROOT = Path(__file__).resolve().parent


def resolve_path(value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else ROOT / p


def load_json(path: Path):
    with path.open('r',encoding='utf-8-sig') as handle:
        return json.load(handle)


def save_atomic(path: Path, value):
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_name(path.name+'.tmp')
    with temp.open('w',encoding='utf-8') as handle:
        json.dump(value,handle,indent=2,ensure_ascii=False)
        handle.write('\n')
    os.replace(temp,path)


def run_once(baseline_path: Path, actual_path: Path,
             differences_path: Path, findings_path: Path, rules_path: Path) -> dict:
    if baseline_path.resolve() == actual_path.resolve():
        raise ValueError('Baseline va Auto phai la HAI file khac nhau.')
    baseline=load_json(baseline_path)
    actual=load_json(actual_path)
    diff=compare_json(baseline, actual)
    engine=NetworkRuleEngine(rules_path)
    result=engine.evaluate(baseline,actual,diff,baseline_name=str(baseline_path),
                           actual_name=str(actual_path))
    diff_obj={'schema':'nettopoai.differences.v1',
              'generated_at_utc':datetime.now(timezone.utc).isoformat(timespec='seconds'),
              'baseline_file':str(baseline_path), 'actual_file':str(actual_path),
              'summary':{'total':len(diff), 'added':sum(d['change']=='ADDED' for d in diff),
                         'removed':sum(d['change']=='REMOVED' for d in diff),
                         'changed':sum(d['change']=='CHANGED' for d in diff)},
              'ignore_policy': ['MAC addresses/collection status','timestamps','OSPF dead time','OSPF DR/BDR role'],
              'differences':diff}
    save_atomic(differences_path,diff_obj)
    save_atomic(findings_path,result)
    s=result['summary']
    print(f"[COMPARE] differences={len(diff)} | checks={s['total_checks']} | PASS={s['pass']} | FAIL={s['fail']} | WARNING={s['warning']} | NEEDS_REVIEW={s['needs_review']} | INSUFFICIENT={s['insufficient_data']}",flush=True)
    for f in result['findings'][:12]:
        print(f"  [{f['status']}] {f['device']}: {f['field']} - {f['message']}",flush=True)
    print(f"  Files: {differences_path} | {findings_path}",flush=True)
    return result


def main(argv=None):
    parser=argparse.ArgumentParser(description='NetTopoAI Universal JSON Compare + Network Rule Engine (no MAC).')
    parser.add_argument('--baseline',default='json/baseline.json')
    parser.add_argument('--auto',default='json/Auto_Collect.json')
    parser.add_argument('--differences',default='json/differences.json')
    parser.add_argument('--output',default='json/findings.json',help='Path of findings.json')
    parser.add_argument('--rules',default='rules/rules.json')
    parser.add_argument('--watch',action='store_true',help='Recompute after baseline or auto JSON changed')
    parser.add_argument('--interval',type=float,default=5,help='File change polling seconds with --watch (default 5)')
    args=parser.parse_args(argv)
    if args.interval <= 0: parser.error('--interval phai > 0')
    baseline=resolve_path(args.baseline); actual=resolve_path(args.auto)
    differences=resolve_path(args.differences); findings=resolve_path(args.output)
    rules=resolve_path(args.rules)
    if not args.watch:
        try: run_once(baseline,actual,differences,findings,rules)
        except (OSError,ValueError,KeyError,json.JSONDecodeError) as ex:
            print(f'[ERROR] {type(ex).__name__}: {ex}',file=sys.stderr);return 1
        return 0
    print('[WATCH] Dang theo doi file JSON; Ctrl+C de dung. Khong can khoi dong lai Collector.',flush=True)
    last=None
    try:
        while True:
            try:
                catalog=rules.with_name('catalog_2000.json')
                tracked=(baseline,actual,rules) + ((catalog,) if catalog.is_file() else ())
                signature=tuple((p.stat().st_mtime_ns,p.stat().st_size) for p in tracked)
                if signature!=last:
                    run_once(baseline,actual,differences,findings,rules)
                    last=signature
            except (OSError,ValueError,KeyError,json.JSONDecodeError) as ex:
                print(f'[WATCH ERROR] {type(ex).__name__}: {ex} (giu nguyen ket qua cu; thu lai lan sau)',file=sys.stderr,flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print('\n[WATCH] Da dung.',flush=True)
    return 0


if __name__=='__main__':
    raise SystemExit(main())