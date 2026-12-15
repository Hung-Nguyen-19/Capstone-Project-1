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

- EVE node power state: every `power_interval` seconds (currently 20).
- Device/port probes: a separate scheduler uses `status_interval` (currently 20 seconds after the previous successful read). A busy console is retried quickly; a failed read retries within five seconds without refreshing the last valid observation.
- EVE inventory/topology and new-device detection: every 30 seconds by default.
- Full configuration: `full_config_interval` after a full round finishes (currently 180 seconds). Normal config jobs leave one of the four slots available for recovered/new nodes.
- A newly discovered node is rendered immediately and its configuration is retried every 20 seconds for the first two minutes.
- `POST /api/devices/refresh-config` queues a read-only collection for one discovered device.
- The auto-collection loop continues until `Ctrl+C`; it waits between rounds so
  it does not continuously overload EVE or device consoles.

Priority order is EVE power polling, recovered-node work, regular interface
probes, newly discovered nodes, then full configuration. A stopped node is not
queried for configuration. Power-generation checks discard results started
before a stop/restart. IOS configuration collection shares the same console
with probes, releases its lock after each command, and yields to waiting
probes before the next command. Its first interface table is published without
waiting for the remaining configuration commands. Commands already running
are allowed to finish; a lower priority IOS config job then defers its slot if
a recovered/new node is waiting and can restart after that urgent work.
Network timeouts and device boot time still add latency.
`live_last_checked` is the last usable probe, while `live_last_attempt` and
`live_probe_error` expose failed attempts. `[PORT]` terminal lines report actual
probe results, separately from `[LIVE]` power polling.

Unknown VPC/end devices in `end_devices.hosts` trigger NET-NODE-002 as a high
warning when absent from the baseline or when an extra instance duplicates an
approved name. Runtime UID identifies each instance; an observed MAC is retained
as supporting identity and is only a fallback key when no UID is supplied. A
later MAC collection does not create a second incident for an existing UID. No CLI
configuration is required. This creates a NEW incident shared by the Alerts
tab, popup feed, and Telegram. Later independent confirmations can produce a
HIGH reminder while the node remains present and running. Known aliases
such as IT/VPC_IT are compared consistently. The host DEVICE_ADDED log waits for
this baseline check instead of generating a duplicate push. Confirmed removal
from live inventory or explicit approval in the baseline resolves the incident;
reappearance outside the baseline reopens it. New router/switch nodes retain
their informational rule result for this case. Duplicate display names remain
separate through collection, snapshot merging, rule evaluation and notifications.
Old name-only host incidents are resolved as migrated (history is retained) when
the live evaluator creates their per-UID replacements.

Each observed arrival has an `observation_episode` token, retained across app
restarts. Two complete successful inventories must confirm disappearance before
the token is discarded, including for UIDs saved by an earlier app run. Failed
API requests do not confirm removal. Reappearance gets a new token, so reuse of
an EVE numeric UID reopens the unknown-host incident even if rules evaluation
missed the absent interval. Starting a node later, gateway changes and config
refreshes do not change this token. Node counts alone cannot identify an unknown
device when one device replaces another.

The existing power poll requests an early inventory scan when its UID set
contains a node not yet in the live inventory. This wakes the existing inventory
worker, coalesces duplicate requests and preserves the regular topology deadline.
A successful scan already in progress can satisfy the request. Failed scans do
not change inventory or spin in an immediate retry loop. An unknown end device
can therefore alert before wiring, Start or CLI configuration collection is done.
Later wiring/Start changes are not a second arrival of the same node.

The three Python modules have separate responsibilities but share one live
service:

- `live_eve.py`: one EVE API session, EVE inventory, probes, Telnet and SSH.
- `auto_collect.py`: full-configuration round scheduling.
- `live_monitor.py`: status state, events, JSON output, stale handling and
  start/stop coordination.

The observer writes `json/live_state.json`, `json/live_events.json`, `json/live_configs.json`, `json/live_actual.json`, `json/live_findings.json`, `json/live_incidents.json`, and `json/live_incidents.db`, and also writes `json/live_status/<device>/device.json` and `ports.json` for each observed node. A successful complete collection replaces the device's configuration, including removed fields. Runtime-only updates preserve saved configuration but clear missing old status/shutdown fields. The merged projection is never read back as a new collection. It never overwrites `baseline.json`.

The live rules loop processes new configuration and runtime evidence and baseline edits. FAIL/WARNING opens a New incident, the next independent observation makes it Ongoing, and an exact-rule PASS confirms Solved. Missing, failed or stale observations cannot solve an incident. The internal SQLite state remains `RESOLVED` to preserve the existing history/schema; the UI, CSV state and Telegram use Solved. Additive evidence columns are migrated automatically without deleting history. The old `json/incidents.json` / `incidents.db` remain a separate manual/offline archive; do not start `monitor.py` as another live incident writer. Restart `app.py` after changing Python source.

`classification_version: 2` makes the current Alerts list show New, Ongoing,
Solved and Collection errors. Findings remain raw evidence inside incidents,
not duplicate active rows. Successful configuration messages are hidden from the
list/history preview; collection failures are available separately and are not
treated as proof that a device is down.

Each live rule carries `evidence_id`, `evidence_at_utc`, `evidence_source` and
`device_uid`. Running rules again against the same measurement does not advance
the incident or its occurrence count. Power confirms node availability and UID
presence; topology confirms peers; probes confirm ports, gateway and observed
IPv4; full collection confirms other configuration fields. Config-only rules do
not acquire a fresh observation timestamp when another probe or rule runs.

IOS probes retain the IPv4 already returned by `show ip interface brief`,
including explicit `unassigned`. VPCS probes retain IP/subnet/gateway from the
existing `show ip` command. These are overlaid immediately without pretending
the full configuration was refreshed. An observed addressing change queues
that UID for priority collection through the existing scheduler. Invalid or
failed probe output is insufficient evidence, not a deleted configuration.

Runtime status semantics:

- Router, switch, firewall, and server status follows EVE's node power state. A running node is `UP` even when its optional CLI probe is unavailable.
- VPCS node state follows EVE power, including when its gateway is unreachable. Two consecutive failed gateway probes create a separate `NET-VPC-001` connectivity warning; they never mean the device has been stopped. The existing VPCS port connectivity projection is independent of node power.
- When EVE reports a node as stopped, the node and every observed interface are immediately rendered `DOWN`. Interface shutdown/link state is still read from CLI or pfSense SSH when available.
- If EVE polling becomes stale, all nodes and ports are rendered `UNKNOWN` to avoid false alarms.
- The frontend polls `/api/live` and `/api/snapshot` every second. The displayed snapshot time uses the live heartbeat and is converted to `Asia/Ho_Chi_Minh` (UTC+7).

Install the live dependencies with `python -m pip install -r requirements-live.txt`. Put the EVE address, lab path, username, and password in `monitoring/live_settings.json`; put pfSense SSH mappings in the collector configuration used by the project before starting `python app.py`.

Use a dedicated EVE account for the monitor when possible. EVE-NG may invalidate an API session when the same account logs in through the web UI. The adapter now detects HTTP 401/403/412 and automatically re-authenticates, but a separate account prevents the browser and dashboard from repeatedly replacing each other's sessions.

`json/live_diagnostics.log` records `[TOPO]` wakeups and `[EVE-AUTH]` login
diagnostics without adding terminal output. It rotates at 1 MiB with two backup
files, uses UTC+7 timestamps and is excluded from Git along with other runtime
files. A log-write failure does not interrupt monitoring or print to the terminal.
The authentication records identify login attempts, request rejection and API
error responses that invalidate authentication. They contain the request suffix
and power/topology origin, never credentials or cookies. The adapter can retry
login within a request, independently of the 20-second power interval; changing
the interface-probe retry does not change EVE REST authentication. These logs do
not change the existing authentication/session policy.

## Capturing a reviewed baseline candidate

The standalone `nettopoai_auto_collect_json_main.py` still reads the current local
connection settings and its parsers are used by live monitoring. Its legacy
one-shot output is not a strict baseline approval workflow: it can include
partial observations and lacks the live node UID anchor. Do not write its output
straight over the approved baseline.

Restore the lab to its intended configuration, remove demo strangers and stop
`app.py`. From `implement_final`, run:

```powershell
py -3.12 -m monitoring.capture_baseline --expected-nodes 18
```

This reads CLI/SSH through the current EveAdapter, not live-state/config caches.
It requires the expected inventory count, all node power UP, complete collection,
fresh host IP/MAC and a stable topology/power check at the end. Missing data,
connected ports observed DOWN, unassigned host IP or an unconfirmed collected
gateway prevent a candidate being written. UID is retained for every row.
The output is `json/baseline_candidate.json`; `baseline.json` is never changed
by this command. Review IPs, masks, routes, VLANs, peers and MAC/UID identity,
back up the approved baseline, then promote only the reviewed candidate.

The IOS Server_Farm path collects the host-relevant interface/running-config/
route/MAC commands, without requiring switch/OSPF diagnostics. Its two long
running-config/interfaces reads allow up to 12 seconds (the observed c3725
running-config took about 5.7 seconds, exceeding the old 4-second timeout).
Other device timeouts and monitoring intervals are unchanged. Command failures
are recorded in the file diagnostics. A MAC mismatch against a legacy baseline
uses the configuration observation timestamp, never the power timestamp. Cached
MAC with failed/stale config therefore cannot generate fresh HIGH reminders.
When a reviewed baseline has the same UID, MAC drift is retained as Needs review
instead of classifying the existing node as an unknown extra device. Actual
unknown names, extra instances and different approved UIDs still alert HIGH.

## Shared notifications and Telegram

`notifications.py` creates a single notification feed for dashboard popups and
Telegram. It runs in the backend every second, so Telegram does not depend on
an open browser. Newly detected or reopened problems notify once.
Events from the same UID within two seconds are grouped into one notice;
dependent port alarms after a device outage are suppressed for at most one minute.
An observed DEVICE_UP clears that outage suppression; PORT_UP or a matching
RESOLVED event clears port-episode suppression. Therefore a new observed failure
after recovery can notify again immediately, including repeated demo cycles.
The runtime PORT_DOWN and its later interface-rule confirmation are one episode.
NEW/REOPENED use the new event's timestamp, never the incident's old first_seen.
Fresh events temporarily blocked by an unsafe source are retried while still
within the one-minute freshness window. Continuous ONGOING observations are not
new episodes. Fast physical toggles entirely between polls cannot be inferred.
Ongoing HIGH/CRITICAL incidents can remind once per new valid evidence ID,
grouped by device in the existing two-second window. Reminder time is the actual
measurement time; it is not the incident's old first detection or a rule-loop
timestamp. Lower-severity ongoing incidents and routine collection stay silent.
Detection
timestamps older than one minute, initial history, and stale monitoring data
are not pushed to either channel. The Alerts tab's New detections filter uses
only the current New lifecycle state; Ongoing and Solved have separate filters.
The first frontend response can display a fresh notice emitted after the page
opened; notices already present before opening/reloading the page remain silent.

Power UID disappearance also wakes inventory early. Reminders stop on the first
successful observation that cannot confirm presence, even while two inventory
scans are still confirming removal. Unknown-host reminders also pause when the
node is stopped. Source loss, failed relevant measurements and confirmed recovery
cancel pending notices and remove stale active toasts. Telegram revalidates each
queued notice/retry against the latest in-memory evidence before sending.
This uses existing polling/threads only, with no extra login or notification
thread and no new terminal logs. Diagnostics stay in `json/live_diagnostics.log`.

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
