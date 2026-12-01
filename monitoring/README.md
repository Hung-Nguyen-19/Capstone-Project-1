# NetTopoAI Incident Monitor

Module của Giai đoạn 2A. Chạy từ thư mục `Implement`:

```powershell
py -3.12 .\monitoring\monitor.py --watch --interval 5
```

Đầu vào: `json/findings.json` (đúng schema `nettopoai.findings.v1` từ bộ 5.000 kịch bản catalog).
Đầu ra: `json/incidents.json` và `json/incidents.db`.

Không ghi đè Collector, `baseline.json` hay `run_compare.py`. Xem hướng dẫn đầy đủ ở `README_HUONG_DAN_INCIDENT_MONITOR.md` trong ZIP.
# Live monitoring mode

The dashboard starts one unified live service when
`monitoring/live_settings.json` has `enabled: true`. Run only:

```powershell
py -3.12 .\app.py
```

Do not run `nettopoai_auto_collect_json_main.py` in parallel with the
dashboard. That legacy command is still kept as a parser/collector library
for compatibility, but the dashboard now calls configuration collection from
`monitoring/auto_collect.py` through the same `EveAdapter` session.

- EVE node power state: every 10 seconds by default.
- Device/port probes: every 10 seconds by default.
- EVE inventory/topology and new-device detection: every 30 seconds by default.
- Full configuration: every 5 minutes, with up to four devices collected concurrently.
- A newly discovered node is rendered immediately and its configuration is retried every 20 seconds for the first two minutes.
- `POST /api/devices/refresh-config` queues a read-only collection for one discovered device.
- The auto-collection loop continues until `Ctrl+C`; it waits between rounds so
  it does not continuously overload EVE or device consoles.

The three Python modules have separate responsibilities but share one live
service:

- `live_eve.py`: one EVE API session, EVE inventory, probes, Telnet and SSH.
- `auto_collect.py`: full-configuration round scheduling.
- `live_monitor.py`: status state, events, JSON output, stale handling and
  start/stop coordination.

The observer writes `json/live_state.json`, `json/live_events.json`, `json/live_configs.json`, `json/live_actual.json`, `json/live_findings.json`, `json/live_incidents.json`, and `json/live_incidents.db`, and also writes `json/live_status/<device>/device.json` and `ports.json` for each observed node. A successful complete collection replaces the device's configuration, including removed fields. Runtime-only updates preserve saved configuration but clear missing old status/shutdown fields. The merged projection is never read back as a new collection. It never overwrites `baseline.json`.

The live rules loop processes new configuration and runtime evidence and baseline edits. It calls the existing incident manager automatically: FAIL/WARNING opens a NEW incident, repeated independent evidence makes it ONGOING, PASS confirms RESOLVED, and recurrence reopens the same incident. Missing or stale evidence cannot resolve incidents. The old `json/incidents.json` / `incidents.db` remain a separate manual/offline archive; do not start `monitor.py` as another live incident writer. Restart `app.py` after changing Python source.

Runtime status semantics:

- Router, switch, firewall, and server status follows EVE's node power state. A running node is `UP` even when its optional CLI probe is unavailable.
- VPCS power state comes from EVE immediately; the gateway shown by `show ip` is probed separately. Two consecutive failed gateway probes produce `DOWN`, a successful probe confirms `UP`, and a temporarily unverified gateway keeps the running VPC `UP` with a gateway warning instead of incorrectly showing `UNKNOWN`.
- When EVE reports a node as stopped, the node and every observed interface are immediately rendered `DOWN`. Interface shutdown/link state is still read from CLI or pfSense SSH when available.
- If EVE polling becomes stale, all nodes and ports are rendered `UNKNOWN` to avoid false alarms.
- The frontend polls `/api/live` and `/api/snapshot` every second. The displayed snapshot time uses the live heartbeat and is converted to `Asia/Ho_Chi_Minh` (UTC+7).

Install the live dependencies with `python -m pip install -r requirements-live.txt`. Put the EVE address, lab path, username, and password in `monitoring/live_settings.json`; put pfSense SSH mappings in the collector configuration used by the project before starting `python app.py`.

Use a dedicated EVE account for the monitor when possible. EVE-NG may invalidate an API session when the same account logs in through the web UI. The adapter now detects HTTP 401/403/412 and automatically re-authenticates, but a separate account prevents the browser and dashboard from repeatedly replacing each other's sessions.

## Shared notifications and Telegram

`notifications.py` creates a single notification feed for dashboard popups and
Telegram. It runs in the backend every second, so Telegram does not depend on
an open browser. New/reopened/escalated problems notify once; ongoing high or
critical problems remind after 60 seconds, warning/medium after 120 seconds.
Routine collection updates and recovery chatter stay silent. Initial history,
stale confirmations and a stale monitoring source do not produce reminders.

Set `TELEGRAM_ENABLED=true`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_CHAT_ID` in the
project `.env`. The chat ID identifies the recipient/group, not the bot. Send
`/start` to the bot before using a private chat. Run these commands from the
project root:

```powershell
py -3.12 -m monitoring.telegram_notify        # configuration flags only
py -3.12 -m monitoring.telegram_notify --test # send one connection test
```

`telegram_notify.py` uses the official outbound `sendMessage` endpoint with
plain text. A separate worker sends messages, applies bounded retries and
skips notices delayed over 60 seconds. Token values and token-bearing request
URLs are never written into status/log messages. `/api/notifications/status`
exposes configuration flags, last delivery error/time and the queue size.
There is no inbound webhook or extra bot process to run. `app.py` must stay up.

See `../../workflow.txt` (in the parent Implement directory) for the complete
project walkthrough.
