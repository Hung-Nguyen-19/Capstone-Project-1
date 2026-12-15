import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import ts from 'typescript'

const source = readFileSync(new URL('../src/alertData.ts', import.meta.url), 'utf8')
const output = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText
const { alertEntries, newAlertEntries, findingEntries, createAlertTracker, createNotificationFeedTracker, formatVietnamTime, shouldNotifyAlert, issueKey, alertDeviceLabel, collectionErrorEntries, notificationIsCurrent } = await import(`data:text/javascript;base64,${Buffer.from(output).toString('base64')}`)
const start = Date.parse('2026-11-29T08:00:00Z')
const at = (seconds) => new Date(start + seconds * 1000).toISOString()
const event = (id, seconds = 1) => ({ event_id: id, event_type: 'DEVICE_DOWN', device: 'Server_Farm',
  state: 'EVENT', severity: 'warning', message: 'Device is down', created_at_utc: at(seconds) })
const finding = { rule_id: 'OSPF-001', device: 'R1', field: 'ospf', severity: 'high', message: 'Neighbor missing' }
const snapshot = (events = [], more = {}) => ({ live_events: events, ...more })

test('converts UTC and explicit offsets to Vietnam time, including date rollover', () => {
  assert.equal(formatVietnamTime('2026-11-29T20:30:01.123456+00:00'), '30/11/2026 · 03:30:01')
  assert.equal(formatVietnamTime('2026-11-30T03:30:01+07:00'), '30/11/2026 · 03:30:01')
  assert.equal(formatVietnamTime('2026-11-29 20:30:01'), '30/11/2026 · 03:30:01')
  assert.equal(formatVietnamTime('invalid'), 'Time unavailable')
  assert.equal(formatVietnamTime(null), 'Time unavailable')
})

test('shows recorded time for every source, sorts newest first, and labels evaluation time honestly', () => {
  const entries = alertEntries(snapshot([event('config', 3)], {
    live_findings: { generated_at_utc: at(2), findings: [finding] },
    findings: { generated_at_utc: at(-10), findings: [{ ...finding, device: 'R2' }] },
    incidents: { incidents: [{ incident_id: 'inc1', first_seen_utc: at(1), last_seen_utc: at(8) }] },
  }))
  assert.deepEqual(entries.map((entry) => entry.timestamp), [at(3), at(2), at(1), at(-10)])
  assert.equal(entries[1].timeLabel, 'Evaluated')
  assert.equal(entries[2].timeLabel, 'Detected')
  assert.equal(entries[0].record.created_at_utc, at(3))
})

test('initial history is silent; only new live event IDs notify and repeated polls stay silent', () => {
  const tracker = createAlertTracker(start)
  assert.deepEqual(tracker.update(snapshot([event('existing', 0)]), start), [])
  const next = snapshot([event('new'), event('existing', 0)])
  assert.equal(tracker.update(next, start + 1000)[0].record.event_id, 'new')
  assert.deepEqual(tracker.update(next, start + 2000), [])
  assert.deepEqual(tracker.update(snapshot([event('new')]), start + 3000), [])
})

test('late historical sources and stale reconnect backlogs never appear as new alerts', () => {
  const tracker = createAlertTracker(start)
  tracker.update(snapshot(), start)
  assert.deepEqual(tracker.update(snapshot([event('old', -1), event('delayed', 5)]), start + 120_000), [])
  assert.equal(tracker.update(snapshot([event('fresh', 121)]), start + 121_000).length, 1)
  assert.deepEqual(tracker.update(snapshot([{ ...event('missing'), created_at_utc: undefined }, event('future', 500)]), start + 122_000), [])
})

test('finding snapshots alone do not create New popup notifications', () => {
  const tracker = createAlertTracker(start)
  tracker.update(snapshot(), start)
  const observed = (seconds, findings) => snapshot([], { live_findings: { generated_at_utc: at(seconds), findings } })
  assert.deepEqual(tracker.update(observed(1, [finding]), start + 1000), [])
  assert.deepEqual(tracker.update(observed(2, [finding]), start + 2000), [])
  tracker.update(observed(3, []), start + 3000)
  assert.deepEqual(tracker.update(observed(4, [finding]), start + 4000), [])
})

test('the same issue in live findings, saved findings, and an incident produces one notification', () => {
  const tracker = createAlertTracker(start)
  tracker.update(snapshot(), start)
  const current = snapshot([], {
    live_findings: { generated_at_utc: at(1), findings: [finding] },
    findings: { generated_at_utc: at(1), findings: [finding] },
    incidents: { incidents: [{ ...finding, incident_id: 'inc1', state: 'NEW', first_seen_utc: at(1) }], recent_events: [
      { event_id: 10, incident_id: 'inc1', event_type: 'NEW', event_at_utc: at(1), detail: finding },
    ] },
  })
  const result = tracker.update(current, start + 1000)
  assert.equal(result.length, 1)
  assert.equal(result[0].record.message, finding.message)
  assert.equal(result[0].record.severity, 'high')
})

test('only NEW and REOPENED lifecycle events notify; ongoing and escalated do not', () => {
  const tracker = createAlertTracker(start)
  tracker.update(snapshot(), start)
  const record = { ...finding, incident_id: 'inc1', state: 'NEW', first_seen_utc: at(1) }
  const current = (type, seconds, state = 'ONGOING') => snapshot([], { incidents: {
    incidents: [{ ...record, state, last_seen_utc: at(seconds) }],
    recent_events: [{ event_id: seconds, incident_id: 'inc1', event_type: type, event_at_utc: at(seconds), detail: {} }],
  } })
  assert.equal(tracker.update(current('NEW', 1), start + 1000).length, 1)
  assert.deepEqual(tracker.update(current('OBSERVED', 2), start + 2000), [])
  assert.deepEqual(tracker.update(current('ESCALATED', 3), start + 3000), [])
  assert.deepEqual(tracker.update(current('RESOLVED', 4, 'RESOLVED'), start + 4000), [])
  assert.equal(tracker.update(current('REOPENED', 5, 'NEW'), start + 5000).length, 1)
})

test('reloading creates a fresh silent baseline and burst notifications are newest first', () => {
  const tracker = createAlertTracker(start)
  tracker.update(snapshot(), start)
  const batch = snapshot([event('first', 1), event('third', 3), event('second', 2)])
  assert.deepEqual(tracker.update(batch, start + 3000).map(({ record }) => record.event_id), ['third', 'second', 'first'])
  assert.deepEqual(createAlertTracker(start + 3000).update(batch, start + 3000), [])
})

test('collection chatter and healthy/resolved records never notify, even when labeled warning or high', () => {
  for (const event_type of ['CONFIG_UPDATED', 'CONFIG_ROUND_COMPLETED', 'DEVICE_RENAMED', 'LINKS_CHANGED',
    'DEVICE_UP', 'PORT_UP', 'SOURCE_RECOVERED', 'RESOLVED', 'OBSERVED']) {
    assert.equal(shouldNotifyAlert({ event_type, state: 'EVENT', severity: 'high' }), false, event_type)
  }
  for (const state of ['RESOLVED', 'RECOVERED', 'UP', 'OK', 'PASS']) {
    assert.equal(shouldNotifyAlert({ state, severity: 'critical' }), false, state)
  }
  for (const status of ['PASS', 'OK', 'INFO']) {
    assert.equal(shouldNotifyAlert({ state: 'NEW', status, severity: 'high' }), false, status)
  }
})

test('meaningful failures notify by severity or explicit outage type; NEW/EVENT alone is insufficient', () => {
  for (const severity of ['warning', 'medium', 'high', 'critical', 'error', ' WARN ']) {
    assert.equal(shouldNotifyAlert({ ...finding, severity, status: 'FAIL' }), true, severity)
  }
  for (const event_type of ['DEVICE_DOWN', 'PORT_DOWN', 'LINK_DOWN', 'SOURCE_LOST', 'DEVICE_ADDED', 'DEVICE_REMOVED']) {
    assert.equal(shouldNotifyAlert({ event_type, state: 'EVENT' }), true, event_type)
  }
  for (const severity of ['info', 'low', 'debug', 'none', undefined]) {
    assert.equal(shouldNotifyAlert({ state: 'NEW', severity }), false, String(severity))
  }
  assert.equal(shouldNotifyAlert({ status: 'FAIL' }), true)
  assert.equal(shouldNotifyAlert({ ...finding, severity: 'low', status: 'FAIL' }), false)
  assert.equal(shouldNotifyAlert({ state: 'EVENT', severity: 'info' }), false)
  assert.equal(shouldNotifyAlert({ event_type: 'SOURCE_LOST', severity: 'warning' }), true)
})

test('only the important events in a mixed realtime batch become toasts; full alert history is retained', () => {
  const tracker = createAlertTracker(start)
  tracker.update(snapshot(), start)
  const current = snapshot([
    { ...event('config', 2), event_type: 'CONFIG_UPDATED', severity: 'info' },
    { ...event('round', 2), event_type: 'CONFIG_ROUND_COMPLETED', severity: 'warning' },
    { ...event('up', 2), event_type: 'PORT_UP', severity: 'info' },
    { ...event('source', 2), event_type: 'SOURCE_LOST', severity: 'warning' },
    { ...event('port', 2), event_type: 'PORT_DOWN' },
    event('down', 2),
  ])
  assert.deepEqual(tracker.update(current, start + 2000).map(({ record }) => record.event_id), ['source', 'port', 'down'])
  assert.equal(alertEntries(current).length, 6)
  assert.deepEqual(tracker.update(current, start + 3000), [])
})

test('severity changes in finding snapshots do not invent New notifications', () => {
  const tracker = createAlertTracker(start)
  const current = (seconds, severity) => snapshot([], { live_findings: {
    generated_at_utc: at(seconds), findings: [{ ...finding, status: 'FAIL', severity }],
  } })
  tracker.update(snapshot(), start)
  assert.deepEqual(tracker.update(current(1, 'low'), start + 1000), [])
  assert.deepEqual(tracker.update(current(2, 'warning'), start + 2000), [])
  assert.deepEqual(tracker.update(current(3, 'warning'), start + 3000), [])
  assert.deepEqual(tracker.update(current(4, 'high'), start + 4000), [])
  assert.deepEqual(tracker.update(current(5, 'high'), start + 5000), [])
})

test('an ongoing incident without a NEW event is not treated as new', () => {
  const tracker = createAlertTracker(start)
  const current = (seconds, severity) => snapshot([], { incidents: { incidents: [{
    ...finding, incident_id: 'inc1', state: 'ONGOING', severity,
    first_seen_utc: at(-100), last_seen_utc: at(seconds),
  }] } })
  tracker.update(current(0, 'low'), start)
  const escalated = tracker.update(current(1, 'high'), start + 1000)
  assert.deepEqual(escalated, [])
  assert.deepEqual(tracker.update(current(2, 'high'), start + 2000), [])
})

const ongoing = (severity, seconds, state = 'ONGOING', live = true) => snapshot([], {
  monitor: { state: live ? 'live' : 'stale', full_config_interval: 180 },
  incidents: { monitor: { safe_to_process: live }, incidents: [{
    ...finding, incident_id: 'inc1', state, severity, first_seen_utc: at(0), last_seen_utc: at(seconds),
  }] },
})

test('ongoing confirmations do not generate repeat popup notifications', () => {
  for (const severity of ['high', 'critical', 'warning', 'medium']) {
    const tracker = createAlertTracker(start)
    tracker.update(ongoing(severity, 0), start)
    for (const seconds of [60, 120, 180]) {
      assert.deepEqual(tracker.update(ongoing(severity, seconds), start + seconds * 1000), [])
    }
  }
})

test('resolution, stale source, unsafe scan, or expired confirmation stay silent', () => {
  for (const next of [ongoing('high', 60, 'RESOLVED'), ongoing('high', 60, 'ONGOING', false), ongoing('high', -1000)]) {
    const tracker = createAlertTracker(start)
    tracker.update(ongoing('high', 0), start)
    assert.deepEqual(tracker.update(next, start + 60_000), [])
  }
  const tracker = createAlertTracker(start)
  tracker.update(ongoing('high', 0), start)
  const unsafe = ongoing('high', 60)
  unsafe.incidents.monitor.safe_to_process = false
  assert.deepEqual(tracker.update(unsafe, start + 60_000), [])
})

test('information and routine collection never get notifications', () => {
  for (const next of [ongoing('info', 120), ongoing('low', 120), snapshot([{
    ...event('config', 120), event_type: 'CONFIG_UPDATED', severity: 'info',
  }], { monitor: { state: 'live' } })]) {
    const tracker = createAlertTracker(start)
    tracker.update(next, start)
    assert.deepEqual(tracker.update(next, start + 120_000), [])
  }
})

test('all-state list groups findings under their incident; Finding filter retains the raw finding with first detected time', () => {
  const current = ongoing('high', 60)
  current.live_findings = { generated_at_utc: at(60), findings: [finding] }
  current.findings = current.live_findings
  assert.equal(alertEntries(current).length, 1)
  const raw = findingEntries(current)
  assert.equal(raw.length, 1)
  assert.equal(raw[0].record.rule_id, finding.rule_id)
  assert.equal(raw[0].timestamp, at(0))
  assert.equal(raw[0].timeLabel, 'Detected')
})

test('high severity problems are shown before lower severity chatter in a burst', () => {
  const tracker = createAlertTracker(start)
  tracker.update(snapshot(), start)
  const batch = snapshot([{ ...event('high', 1), severity: 'high' }, event('warning', 2)])
  assert.deepEqual(tracker.update(batch, start + 2000).map(({ record }) => record.event_id), ['high', 'warning'])
})

test('shared backend feed is silent on initial load and displays each new notice once', () => {
  const tracker = createNotificationFeedTracker(start)
  const notice = (id, seconds, kind) => ({ id, emitted_at_utc: at(seconds), timestamp: at(seconds),
    record: event(id, seconds), priority: 3, timeLabel: 'Detected', notificationKind: kind })
  assert.deepEqual(tracker.update({ notification_feed: [notice('old', 0)] }, start), [])
  const data = { notification_feed: [notice('new', 1), notice('old', 0)] }
  assert.equal(tracker.update(data, start + 1000)[0].id, 'new')
  assert.deepEqual(tracker.update(data, start + 2000), [])
  assert.deepEqual(tracker.update({ notification_feed: [notice('reminder', 61, 'reminder')] }, start + 61_000), [])
})

test('New detections uses detection events rather than a stale NEW incident state', () => {
  const current = snapshot([{ ...event('down', 86401), event_type: 'PORT_DOWN' }], {
    incidents: { incidents: [
      { ...finding, incident_id: 'old', state: 'NEW', first_seen_utc: at(1) },
      { ...finding, incident_id: 'fresh', state: 'ONGOING', first_seen_utc: at(86402) },
    ], new_events: [{ event_id: 7, incident_id: 'fresh', event_type: 'NEW', event_at_utc: at(86402) }] },
  })
  const entries = newAlertEntries(current)
  assert.deepEqual(entries.map(({ record }) => record.event_id), [7, 'down'])
  assert.equal(entries[0].timestamp, at(86402))
})

test('shared feed does not calculate extra client-side reminders or replay a delayed backlog', () => {
  const tracker = createNotificationFeedTracker(start)
  const active = { ...ongoing('high', 0), notification_feed: [] }
  tracker.update(active, start)
  assert.deepEqual(tracker.update({ ...ongoing('high', 60), notification_feed: [] }, start + 60_000), [])
  assert.deepEqual(tracker.update({ notification_feed: [{ id: 'late', emitted_at_utc: at(1), timestamp: at(1), record: event('late') }] }, start + 120_000), [])
})

test('first API response keeps a new detection emitted after the page opened', () => {
  const tracker = createNotificationFeedTracker(start)
  const feed = [{ id: 'during-load', timestamp: at(1), emitted_at_utc: at(3), record: {
    rule_id: 'NET-NODE-002', device: 'VPC9', device_uid: 'lab:18', severity: 'medium', state: 'REOPENED',
  } }]
  assert.equal(tracker.update({ notification_feed: feed }, start + 4000).length, 1)
  assert.deepEqual(tracker.update({ notification_feed: feed }, start + 5000), [])
  const reloaded = createNotificationFeedTracker(start + 5000)
  assert.deepEqual(reloaded.update({ notification_feed: feed }, start + 6000), [])
})

test('unknown VPC NEW incident appears in New detections and produces one popup', () => {
  const record = { rule_id: 'NET-NODE-002', device: 'VPC_DEMO', field: 'host', state: 'NEW',
    severity: 'medium', status: 'WARNING', message: 'Unknown end device outside baseline', incident_id: 'vpc-new' }
  const added = { ...event('added'), event_type: 'DEVICE_ADDED', baseline_check_pending: true }
  assert.equal(shouldNotifyAlert(added), false)
  const entries = newAlertEntries({ live_events: [added], incidents: { incidents: [record], new_events: [
    { event_id: 1, incident_id: record.incident_id, event_type: 'NEW', event_at_utc: at(1) },
  ] } })
  assert.equal(entries.length, 1)
  assert.equal(entries[0].record.device, 'VPC_DEMO')
  const tracker = createNotificationFeedTracker(start)
  tracker.update({ notification_feed: [] }, start)
  const snapshot = { notification_feed: [{ ...entries[0], emitted_at_utc: at(6), priority: 2 }] }
  assert.equal(tracker.update(snapshot, start + 6000).length, 1)
  assert.deepEqual(tracker.update(snapshot, start + 7000), [])
})

test('same-name VPCs have distinct identity and each fresh reopened episode can show a popup', () => {
  const tracker = createNotificationFeedTracker(start)
  tracker.update({ notification_feed: [] }, start)
  const row = (uid) => ({ device: 'VPC', device_uid: uid, field: 'host', rule_id: 'NET-NODE-002',
    severity: 'medium', state: 'REOPENED', first_seen_utc: at(-86400), mac_address: '00:50:79:66:68:01' })
  assert.notEqual(issueKey(row('lab:18')), issueKey(row('lab:19')))
  assert.equal(alertDeviceLabel(row('lab:18')), 'VPC')
  assert.equal(alertDeviceLabel(row('lab:19')), 'VPC')
  const notices = ['lab:18', 'lab:19'].map((uid) => ({ id: uid + ':episode1', record: row(uid),
    timestamp: at(1), emitted_at_utc: at(3), priority: 2 }))
  assert.equal(tracker.update({ notification_feed: notices }, start + 3000).length, 2)
  assert.deepEqual(tracker.update({ notification_feed: notices }, start + 4000), [])
  const reopened = { ...notices[0], id: 'lab:18:episode2', timestamp: at(10), emitted_at_utc: at(12) }
  assert.equal(tracker.update({ notification_feed: [reopened, ...notices] }, start + 12000).length, 1)
  assert.deepEqual(tracker.update({ notification_feed: [{ ...reopened, id: 'old', timestamp: at(-120), emitted_at_utc: at(13) }] }, start + 13000), [])
})

test('observation classification separates New Ongoing Solved and collection failures without duplicate findings', () => {
  const data = { incidents: { classification_version: 2, incidents: [
    { ...finding, incident_id: 'new', state: 'NEW', first_seen_utc: at(1) },
    { ...finding, incident_id: 'ongoing', state: 'ONGOING', evidence_at_utc: at(20) },
    { ...finding, incident_id: 'solved', state: 'RESOLVED', resolved_at_utc: at(30) },
  ], new_events: [{ incident_id: 'ongoing', event_type: 'NEW', event_at_utc: at(1) }] },
  live_events: [{ ...event('success'), event_type: 'CONFIG_UPDATED' }],
  findings: { findings: [finding] }, devices: [{ uid: 'r', name: 'R1', config_error: 'TimeoutError', config_error_at: at(3) }] }
  const entries = alertEntries(data)
  assert.equal(entries.length, 4)
  assert.deepEqual(newAlertEntries(data).map(e => e.record.incident_id), ['new'])
  assert.equal(entries.find(e => e.record.incident_id === 'ongoing').timeLabel, 'Last confirmed')
  assert.equal(collectionErrorEntries(data).length, 1)
  assert.equal(entries.filter(e => e.record.event_type === 'CONFIG_UPDATED').length, 0)
  assert.equal(shouldNotifyAlert({ event_type: 'COLLECTION_FAILED', severity: 'high' }), false)
})

test('fresh managed high reminders show once and stop after source loss recovery or disappearing UID', () => {
  const record = { incident_id: 'ip', rule_id: 'NET-IP-001', device: 'BO3', device_uid: 'r',
    field: 'interfaces.e0/0.ip_address', state: 'ONGOING', event_type: 'REMINDER', severity: 'high',
    evidence_source: 'probe', evidence_id: 'sample1', evidence_at_utc: at(20) }
  const notice = { id: 'remind1', notificationKind: 'reminder', timestamp: at(20), emitted_at_utc: at(22), record }
  const data = { monitor: { state: 'live' }, devices: [{ uid: 'r', presence_confirmed: true,
    observation_evidence: { probe: at(20) }, observation_ids: { probe: 'sample1' } }],
    incidents: { incidents: [record] }, notification_feed: [notice] }
  const tracker = createNotificationFeedTracker(start)
  tracker.update({ notification_feed: [] }, start)
  assert.equal(tracker.update(data, start + 23000).length, 1)
  assert.deepEqual(tracker.update(data, start + 24000), [])
  assert.equal(notificationIsCurrent(notice, { ...data, monitor: { state: 'error' } }), false)
  assert.equal(notificationIsCurrent(notice, { ...data, devices: [] }), false)
  assert.equal(notificationIsCurrent(notice, { ...data, incidents: { incidents: [{ ...record, state: 'RESOLVED' }] } }), false)
  assert.equal(notificationIsCurrent({ ...notice, record: { ...record, severity: 'medium' } }, data), false)
  const recovered = structuredClone(data)
  recovered.devices[0].observation_ids.probe = 'sample2'
  assert.equal(notificationIsCurrent(notice, recovered), false)
})

test('unknown-device reminder pauses while stopped even before inventory removes its row', () => {
  const record = { incident_id: 'unknown', rule_id: 'NET-NODE-002', device_uid: 'v', severity: 'high', state: 'ONGOING',
    evidence_source: 'power', evidence_id: 'p1', evidence_at_utc: at(20), actual: { observation_episode: 'arrival1' } }
  const notice = { id: 'unknown1', notificationKind: 'reminder', record }
  const data = { monitor: { state: 'live' }, devices: [{ uid: 'v', presence_confirmed: true, power_status: 'up',
    observation_episode: 'arrival1', observation_evidence: { power: at(20) }, observation_ids: { power: 'p1' } }] }
  assert.equal(notificationIsCurrent(notice, data), true)
  data.devices[0].power_status = 'down'
  assert.equal(notificationIsCurrent(notice, data), false)
  assert.equal(notificationIsCurrent({ ...notice, notificationKind: undefined }, data), true) // Initial discovery can be unstarted.
})

test('a reminder involving multiple devices requires current evidence for every participant', () => {
  const member = uid => ({ device_uid: uid, field: 'interfaces.e0/0.ip_address', evidence_source: 'probe',
    evidence_id: uid + ':sample1', evidence_at_utc: at(20) })
  const record = { incident_id: 'duplicate', rule_id: 'NET-IP-008', state: 'ONGOING', severity: 'high',
    evidence_source: 'composite', evidence_id: JSON.stringify([member('r'), member('s')]) }
  const notice = { id: 'duplicate1', notificationKind: 'reminder', record }
  const data = { monitor: { state: 'live' }, devices: ['r', 's'].map(uid => ({ uid, presence_confirmed: true,
    observation_evidence: { probe: at(20) }, observation_ids: { probe: uid + ':sample1' } })) }
  assert.equal(notificationIsCurrent(notice, data), true)
  data.devices[1].observation_ids.probe = 'recovered-sample'
  assert.equal(notificationIsCurrent(notice, data), false)
})

test('all alert labels use topology names without a node-number suffix', () => {
  const devices = [{ uid: 'r4', name: 'BO3' }, { uid: 'r1', name: 'BO1' },
    { uid: 'h', name: 'HS' }, { uid: 's', name: 'Sw1' }, { uid: 'i', name: 'VPC_IT' }]
  assert.equal(alertDeviceLabel({ device: 'bo3', device_uid: 'r4' }, devices), 'BO3')
  assert.equal(alertDeviceLabel({ device: 'bo1' }, devices), 'BO1')
  assert.equal(alertDeviceLabel({ device: 'switch_hs' }, devices), 'HS')
  assert.equal(alertDeviceLabel({ device: 'sw1' }, devices), 'Sw1')
  assert.equal(alertDeviceLabel({ device: 'it' }, devices), 'VPC_IT')
  assert.equal(alertDeviceLabel({ device: 'bo3,sw1' }, devices), 'BO3, Sw1')
  assert.equal(alertDeviceLabel({ device: 'vpc9', device_uid: 'removed:99' }, devices), 'VPC9')
})
