"""Unified full-configuration collection for the live EVE service.

This module deliberately does not authenticate to EVE.  It receives the
already-running :class:`LiveMonitor` and schedules device configuration jobs
through its shared ``EveAdapter``.  The adapter owns the single EVE REST
session; this module only decides which devices belong to a collection round.

Keeping the round scheduler here makes the distinction clear:

* ``live_eve.py`` owns EVE API/session and device console operations.
* ``auto_collect.py`` owns full-configuration rounds and their summaries.
* ``live_monitor.py`` owns runtime state, events, JSON files and stop/start.
"""
from __future__ import annotations

import copy
import time
from concurrent.futures import Future
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - imported only for type checkers
    from .live_monitor import LiveMonitor


class AutoCollector:
    """Run full configuration rounds through one already-authenticated service."""

    def __init__(self, monitor: "LiveMonitor") -> None:
        self.monitor = monitor

    def _select_uids(self, *, force_full: bool) -> list[tuple[str, dict[str, Any]]]:
        """Reserve devices for one round without holding the state lock during I/O."""
        monitor = self.monitor
        now = time.time()
        selected: list[tuple[str, dict[str, Any]]] = []
        with monitor.lock:
            for uid, item in monitor.inventory.items():
                record = monitor.records.get(uid)
                if not record or record.get("power") != "up":
                    continue
                if uid in monitor.pending_configs or uid in monitor.pending_probes:
                    continue
                born = record.get("born") or 0
                urgent = uid in monitor.config_requests or (
                    born and now - born < monitor.settings["new_device_window"]
                    and record.get("next_config", 0) <= now
                )
                due = record.get("next_config", 0) <= now
                if not force_full and not (urgent or due):
                    continue
                monitor.pending_configs.add(uid)
                monitor.config_requests.discard(uid)
                record["config_status"] = "collecting"
                selected.append((uid, copy.deepcopy(item)))
        return selected

    def collect_once(self, *, force_full: bool = False) -> dict[str, Any]:
        """Collect one round and wait for all reserved devices to finish.

        A full round still uses the bounded executor from ``LiveMonitor``.  The
        status loop remains independent, while ``EveAdapter.request`` serializes
        REST calls through the same authenticated session.
        """
        monitor = self.monitor
        selected = self._select_uids(force_full=force_full)
        futures: list[Future[Any]] = []
        for uid, item in selected:
            futures.append(monitor.configs.submit(monitor._config_job, uid, item))

        failures = 0
        for future in futures:
            try:
                future.result()
            except Exception:
                # _config_job records the per-device error.  Keep one failed
                # device from terminating the entire long-running service.
                failures += 1

        # ``_config_job`` records expected device/console failures instead of
        # raising them, so include those results in the round summary too.
        with monitor.lock:
            failures += sum(
                1 for uid, _ in selected
                if monitor.records.get(uid, {}).get('config_status') == 'waiting'
            )

        with monitor.lock:
            data = monitor.payload()
            if monitor.settings.get("merge_full_snapshot"):
                monitor._merge_current_snapshot()
        return {
            "requested": len(selected),
            "completed": max(0, len(selected) - failures),
            "failed": failures,
            "full": force_full,
            "updated_at_utc": data["monitor"].get("last_update"),
        }

    def auto_collect(self, *, force_full: bool = False) -> dict[str, Any]:
        """Named entry point used by the unified monitor loop."""
        return self.collect_once(force_full=force_full)

    def has_urgent_work(self) -> bool:
        """Return whether a new/explicit config should run before next full round."""
        now = time.time()
        with self.monitor.lock:
            for uid, record in self.monitor.records.items():
                if uid in self.monitor.pending_configs or uid in self.monitor.pending_probes:
                    continue
                if uid in self.monitor.config_requests:
                    return True
                born = record.get("born") or 0
                if born and now - born < self.monitor.settings["new_device_window"] \
                        and record.get("next_config", 0) <= now:
                    return True
                # A node that was powered off during the first inventory may
                # become available after the first full round. Collect it as
                # soon as its normal per-device deadline is reached.
                if record.get("next_config", 0) <= now:
                    return True
        return False
