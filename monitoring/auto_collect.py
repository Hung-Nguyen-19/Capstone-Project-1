"""Bounded config scheduling: recovered nodes, new nodes, then full scans."""
from __future__ import annotations
import copy
import time


class AutoCollector:
    def __init__(self, monitor):
        self.monitor = monitor
        self.jobs = {}
        self.full_due = set()
        self.full_active = False
        self.round_counts = {'requested': 0, 'completed': 0, 'failed': 0}

    def _select_uids(self, *, force_full=False):
        m, now = self.monitor, time.time()
        with m.lock:
            if force_full and not self.full_active:
                self.full_due = {uid for uid, r in m.records.items() if r['power'] == 'up'}
                self.full_active = True
                self.round_counts = {'requested': 0, 'completed': 0, 'failed': 0}
            self.full_due.intersection_update(uid for uid, r in m.records.items() if r['power'] == 'up')
            candidates = []
            for uid, item in m.inventory.items():
                r = m.records[uid]
                if r['power'] != 'up' or uid in self.jobs or uid in m.pending_configs or uid in m.pending_probes:
                    continue
                due = r.get('next_config', 0) <= now
                if not due and uid not in self.full_due and uid not in m.config_requests:
                    continue
                if r['config_status'] == 'waiting' and not due:
                    continue
                new = bool(r.get('born') and now - r['born'] < m.settings['new_device_window'])
                priority = 0 if r.get('recovery_pending') or uid in m.config_requests else 1 if new else 2
                candidates.append((priority, r.get('next_config', 0), uid, item))
            selected = []
            capacity = max(0, int(m.settings['config_workers']) - len(m.pending_configs))
            # Keep one slot available for a recovered/new node while a full
            # round is in progress (when at least two workers are configured).
            ordinary = sum(m.records.get(uid, {}).get('config_priority', 2) == 2 for uid in m.pending_configs)
            regular_limit = max(1, int(m.settings['config_workers']) - 1)
            for priority, _, uid, item in sorted(candidates, key=lambda row: row[:3]):
                if len(selected) >= capacity:
                    break
                if priority == 2 and ordinary >= regular_limit:
                    continue
                m.pending_configs.add(uid)
                m.records[uid]['config_priority'] = priority
                ordinary += int(priority == 2)
                m.config_requests.discard(uid)
                m.records[uid]['config_status'] = 'collecting'
                selected.append((uid, {**copy.deepcopy(item),
                    '_power_generation': m.records[uid].get('power_generation', 0),
                    '_config_priority': priority}))
            return selected

    def collect_once(self, *, force_full=False):
        m = self.monitor
        completed = failed = 0
        for uid, future in list(self.jobs.items()):
            if not future.done():
                continue
            del self.jobs[uid]
            was_full = uid in self.full_due
            job_failed = 0
            try:
                future.result()
                with m.lock:
                    status = m.records.get(uid, {}).get('config_status')
                    if status == 'deferred':
                        continue
                    job_failed = int(status == 'waiting')
            except Exception:
                job_failed = 1
            failed += job_failed
            if was_full:
                self.round_counts['requested'] += 1
                self.round_counts['completed'] += 1 - job_failed
                self.round_counts['failed'] += job_failed
            self.full_due.discard(uid)
            completed += 1
        selected = self._select_uids(force_full=force_full)
        for uid, item in selected:
            self.jobs[uid] = m.configs.submit(m._config_job, uid, item)
        finished = self.full_active and not self.full_due
        if finished:
            self.full_active = False
        return {'requested': completed, 'completed': completed - failed, 'failed': failed,
                'scheduled': len(selected), 'round_finished': finished,
                'round_counts': dict(self.round_counts),
                'full': force_full, 'updated_at_utc': m.payload()['monitor'].get('last_update')}

    def auto_collect(self, *, force_full=False):
        return self.collect_once(force_full=force_full)

    def has_urgent_work(self):
        if self.jobs or self.full_active:
            return True
        with self.monitor.lock:
            return any(r['power'] == 'up' and (r.get('next_config', 0) <= time.time()
                       or uid in self.monitor.config_requests)
                       for uid, r in self.monitor.records.items())
