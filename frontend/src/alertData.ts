export type AlertRecord = Record<string, any>
export type AlertEntry = {
  id: string
  record: AlertRecord
  timestamp?: string
  timeLabel: 'Detected' | 'Evaluated' | 'Last confirmed' | 'Solved'
  notificationKind?: 'reminder'
  emitted_at_utc?: string
  priority?: number
}

const vietnamTime = new Intl.DateTimeFormat('vi-VN', {
  timeZone: 'Asia/Ho_Chi_Minh', day: '2-digit', month: '2-digit', year: 'numeric',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
})

export function parseTimestamp(value: unknown): Date | undefined {
  if (typeof value !== 'string' || !value.trim()) return undefined
  const iso = value.trim().replace(' ', 'T')
  // Legacy collector timestamps without an offset are also UTC.
  const date = new Date(/(?:Z|[+-]\d{2}:?\d{2})$/i.test(iso) ? iso : `${iso}Z`)
  return Number.isNaN(date.getTime()) ? undefined : date
}

export function formatVietnamTime(value: unknown): string {
  const date = parseTimestamp(value)
  if (!date) return 'Time unavailable'
  const parts = Object.fromEntries(vietnamTime.formatToParts(date).map(({ type, value }) => [type, value]))
  return `${parts.day}/${parts.month}/${parts.year} · ${parts.hour}:${parts.minute}:${parts.second}`
}

export function recordTimestamp(record: AlertRecord): string | undefined {
  return [record.created_at_utc, record.event_at_utc, record.first_seen_utc, record.detected_at_utc]
    .find((value) => parseTimestamp(value))
}

export function issueKey(record: AlertRecord): string {
  return JSON.stringify([record.rule_id || '', record.device_uid || record.uid || String(record.device || '').toLowerCase(), record.field || ''])
}

export function alertDeviceLabel(record: AlertRecord, devices: AlertRecord[] = []): string {
  const name = record.device || 'Network scope'
  const uid = record.device_uid || record.uid
  const exact = uid && devices.find(device => device.uid === uid)
  if (exact?.name) return exact.name
  const key = (value: unknown) => {
    const normalized = String(value || '').toLowerCase().replace(/[^a-z0-9]/g, '')
    return ({ switchhs: 'hs', it: 'vpcit', kt: 'vpckt', guess: 'vpcguess' } as Record<string, string>)[normalized] || normalized
  }
  return String(name).split(',').map(part => {
    const matches = devices.filter(device => key(device.name) === key(part))
    if (matches.length === 1) return matches[0].name
    const known: Record<string, string> = { bo1: 'BO1', bo2: 'BO2', bo3: 'BO3', hs: 'HS',
      coreswitch: 'Core_Switch', routercenter: 'Router_Center', serverfarm: 'Server_Farm',
      fwexternal: 'FW_external', fwinternal: 'FW_internal', vpcit: 'VPC_IT', vpckt: 'VPC_KT', vpcguess: 'VPC_GUESS' }
    const numbered = /^(bo|vpc|sw)(\d+)$/.exec(key(part))
    return known[key(part)] || (numbered ? ({ bo: 'BO', vpc: 'VPC', sw: 'Sw' }[numbered[1] as 'bo' | 'vpc' | 'sw'] + numbered[2]) : part.trim())
  }).join(', ')
}

export function eventEntry(record: AlertRecord, source = 'live'): AlertEntry {
  const timestamp = recordTimestamp(record)
  return { id: `${source}:${record.event_id ?? issueKey(record)}:${record.event_type || ''}:${timestamp || ''}`,
    record, timestamp, timeLabel: 'Detected' }
}

const notificationSeverities: Record<string, number> = {
  WARNING: 1, WARN: 1, MEDIUM: 2, HIGH: 3, ERROR: 3, CRITICAL: 4, FATAL: 4,
}
const routineEvents = new Set([
  'CONFIG_UPDATED', 'CONFIG_ROUND_COMPLETED', 'COLLECTION_FAILED', 'DEVICE_RENAMED', 'LINKS_CHANGED',
  'DEVICE_UP', 'PORT_UP', 'LINK_UP', 'SOURCE_RECOVERED', 'RESOLVED', 'RECOVERED', 'OBSERVED', 'ONGOING', 'ESCALATED',
])
const importantEvents = new Set(['DEVICE_DOWN', 'PORT_DOWN', 'LINK_DOWN', 'DEVICE_ADDED', 'DEVICE_REMOVED', 'SOURCE_LOST'])
const healthyStates = new Set(['PASS', 'OK', 'NORMAL', 'UP', 'RESOLVED', 'RECOVERED', 'INFO'])
const failedStates = new Set(['FAIL', 'FAILED', 'ERROR', 'DOWN'])
const normalized = (value: unknown) => String(value || '').trim().toUpperCase()

// State NEW/EVENT alone does not mean an incident needs attention. Successful
// collection summaries are operational logs, even when a partial round was
// labeled warning. Actual outages still notify if their severity was omitted.
function notificationPriority(record: AlertRecord): number {
  const type = normalized(record.event_type)
  const state = normalized(record.state)
  const status = normalized(record.status || record.detail?.status)
  if (type === 'DEVICE_ADDED' && record.baseline_check_pending) return 0
  if (routineEvents.has(type) || healthyStates.has(state) || healthyStates.has(status)) return 0
  const severity = normalized(record.severity || record.detail?.severity || record.detail?.to)
  const priority = notificationSeverities[severity] || 0
  if (importantEvents.has(type)) return Math.max(1, priority)
  if (priority) return priority
  // Unknown/absent severity must not hide a positively reported failure.
  return !severity && (failedStates.has(status) || failedStates.has(state)) ? 1 : 0
}

export function shouldNotifyAlert(record: AlertRecord): boolean {
  return notificationPriority(record) > 0
}

export function findingEntries(snapshot: AlertRecord): AlertEntry[] {
  const entries = new Map<string, AlertEntry>()
  for (const source of ['live_findings', 'findings']) {
    const document = snapshot[source]
    for (const record of document?.findings || []) {
      const key = issueKey(record)
      if (entries.has(key)) continue
      const incident = (snapshot.incidents?.incidents || []).find((item: AlertRecord) => issueKey(item) === key && ['NEW', 'ONGOING'].includes(item.state))
      const detected = recordTimestamp(record)
      entries.set(key, { id: `${source}:${key}`, record,
        timestamp: detected || incident?.first_seen_utc || document.generated_at_utc,
        timeLabel: detected || incident?.first_seen_utc ? 'Detected' : 'Evaluated' })
    }
  }
  return [...entries.values()]
}

export function alertEntries(snapshot: AlertRecord): AlertEntry[] {
  if (snapshot.incidents?.classification_version === 2) {
    const entries: AlertEntry[] = (snapshot.incidents.incidents || []).map((record: AlertRecord) => ({
      id: `incident:${record.incident_id}`, record,
      timestamp: record.state === 'RESOLVED' ? record.resolved_at_utc : record.evidence_at_utc || record.first_seen_utc,
      timeLabel: record.state === 'RESOLVED' ? 'Solved' : record.state === 'ONGOING' ? 'Last confirmed' : 'Detected',
    }))
    return [...entries, ...collectionErrorEntries(snapshot)].sort((a, b) =>
      (parseTimestamp(b.timestamp)?.getTime() || 0) - (parseTimestamp(a.timestamp)?.getTime() || 0))
  }
  const entries: AlertEntry[] = (snapshot.live_events || []).map((record: AlertRecord) => eventEntry(record))
  const linked = new Set((snapshot.incidents?.incidents || []).filter((record: AlertRecord) => ['NEW', 'ONGOING'].includes(record.state)).map(issueKey))
  entries.push(...findingEntries(snapshot).filter(({ record }) => !linked.has(issueKey(record))))
  entries.push(...(snapshot.incidents?.incidents || []).map((record: AlertRecord) => ({
    id: `incident:${record.incident_id || issueKey(record)}`, record,
    timestamp: recordTimestamp(record), timeLabel: 'Detected' as const,
  })))
  return entries.sort((a, b) => (parseTimestamp(b.timestamp)?.getTime() || 0) - (parseTimestamp(a.timestamp)?.getTime() || 0))
}

// "New" describes a detection event, not an incident whose database state
// happened to remain NEW after yesterday's scan.
export function newAlertEntries(snapshot: AlertRecord): AlertEntry[] {
  if (snapshot.incidents?.classification_version === 2) return alertEntries(snapshot).filter(({ record }) => record.state === 'NEW')
  const incidents = snapshot.incidents?.incidents || []
  const openings = snapshot.incidents?.new_events ??
    (snapshot.incidents?.recent_events || []).filter((event: AlertRecord) => ['NEW', 'REOPENED'].includes(event.event_type))
  const entries = (snapshot.live_events || [])
    .filter((event: AlertRecord) => shouldNotifyAlert(event))
    .map((event: AlertRecord) => eventEntry(event)) as AlertEntry[]
  for (const event of openings) {
    const incident = incidents.find((item: AlertRecord) => item.incident_id === event.incident_id) || {}
    const detail = event.detail || {}
    const record = { ...incident, ...event, state: event.event_type,
      severity: detail.severity || incident.severity,
      message: detail.message || incident.message || event.message }
    if (!shouldNotifyAlert(record)) continue
    entries.push({ ...eventEntry(record, 'incident-new'), timestamp: event.event_at_utc, timeLabel: 'Detected' })
  }
  return entries.sort((a, b) => (parseTimestamp(b.timestamp)?.getTime() || 0) - (parseTimestamp(a.timestamp)?.getTime() || 0))
}

export function collectionErrorEntries(snapshot: AlertRecord): AlertEntry[] {
  const rows: AlertEntry[] = []
  const keys = new Set<string>()
  for (const device of snapshot.devices || []) {
    for (const [kind, error, at] of [
      ['configuration', device.config_error, device.config_error_at],
      ['probe', device.live_probe_error, device.live_last_attempt],
    ]) {
      if (!error) continue
      keys.add(`${device.uid}:${kind}`)
      rows.push({ id: `collection:${device.uid}:${kind}`, record: { state: 'COLLECTION_ERROR',
        device: device.name, device_uid: device.uid, severity: 'warning', field: kind, message: String(error) },
        timestamp: at, timeLabel: 'Last confirmed' })
    }
  }
  for (const event of snapshot.live_events || []) {
    const key = `${event.device_uid}:${event.collection_kind}`
    if (event.event_type !== 'COLLECTION_FAILED' || keys.has(key)) continue
    keys.add(key)
    rows.push({ ...eventEntry({ ...event, state: 'COLLECTION_ERROR' }), id: `collection:${key}` })
  }
  for (const [kind, error] of [['source', snapshot.monitor?.state === 'error' ? snapshot.monitor.message : ''],
    ['topology', snapshot.monitor?.topology_error]]) {
    if (error) rows.push({ id: `collection:${kind}`, record: { state: 'COLLECTION_ERROR', device: 'EVE-NG',
      severity: 'warning', field: kind, message: error }, timeLabel: 'Last confirmed' })
  }
  return rows
}

export function notificationIsCurrent(entry: AlertEntry, snapshot: AlertRecord): boolean {
  const record = entry.record
  if (record.evidence_source === 'composite') {
    try {
      const members = JSON.parse(record.evidence_id) as AlertRecord[]
      return members.length > 0 && members.every(m => notificationIsCurrent({ ...entry, record: { ...record, ...m, related_alerts: [] } }, snapshot))
    } catch { return false }
  }
  if ((record.related_alerts || []).some((r: AlertRecord) => r.evidence_id && !notificationIsCurrent({ ...entry, record: r }, snapshot))) return false
  if (!record.evidence_id) return entry.notificationKind !== 'reminder'
  const device = (snapshot.devices || []).find((d: AlertRecord) => d.uid === record.device_uid)
  if (!device || snapshot.monitor?.state !== 'live' || !device.presence_confirmed ||
      device.observation_evidence?.[record.evidence_source] !== record.evidence_at_utc) return false
  if (record.runtime_condition === 'device_down' && device.status !== 'down') return false
  if (record.runtime_condition === 'port_down' && !(device.interfaces || []).some((p: AlertRecord) =>
    `interfaces.${p.name}.status` === record.field && p.status === 'down')) return false
  if (device.observation_ids?.[record.evidence_source] && device.observation_ids[record.evidence_source] !== record.evidence_id) return false
  if (record.rule_id === 'NET-NODE-002' && (record.actual?.observation_episode !== device.observation_episode ||
      entry.notificationKind === 'reminder' && device.power_status !== 'up')) return false
  if (entry.notificationKind === 'reminder' && !['HIGH', 'CRITICAL', 'ERROR', 'FATAL'].includes(normalized(record.severity))) return false
  return !(snapshot.incidents?.incidents || []).some((r: AlertRecord) => r.incident_id === record.incident_id && r.state === 'RESOLVED')
}

// Keep this tracker outside page components so navigation never replays alerts.
// A first snapshot is a silent baseline; delayed history and reconnect backlogs
// older than one minute are never presented as new real-time notifications.
export function createAlertTracker(startedAt = Date.now()) {
  let initialized = false
  const seen = new Set<string>()
  const sessionStart = Math.floor(startedAt / 1000) * 1000
  return {
    update(snapshot: AlertRecord, now = Date.now()): AlertEntry[] {
      const openings = snapshot.incidents?.new_events ?? snapshot.incidents?.recent_events ?? []
      const events = [
        ...(snapshot.live_events || []).map((record: AlertRecord) => eventEntry(record)),
        ...openings
          .filter((record: AlertRecord) => ['NEW', 'REOPENED'].includes(record.event_type))
          .map((record: AlertRecord) => {
            const incident = (snapshot.incidents?.incidents || []).find((item: AlertRecord) => item.incident_id === record.incident_id)
            return eventEntry({ ...incident, ...record, state: record.event_type,
              severity: record.detail?.severity || incident?.severity,
              message: record.detail?.message || incident?.message || record.message || record.event_type }, 'incident-event')
          }),
      ] as AlertEntry[]
      const fresh: AlertEntry[] = []
      for (const entry of events) {
        if (seen.has(entry.id)) continue
        seen.add(entry.id)
        const at = parseTimestamp(entry.timestamp)?.getTime()
        if (initialized && shouldNotifyAlert(entry.record) && at !== undefined && at >= sessionStart && at >= now - 60_000 && at <= now + 5_000) {
          fresh.push(entry)
        }
      }
      initialized = true
      while (seen.size > 4000) seen.delete(seen.values().next().value!)
      return fresh.sort((a, b) => notificationPriority(b.record) - notificationPriority(a.record) ||
        parseTimestamp(b.timestamp)!.getTime() - parseTimestamp(a.timestamp)!.getTime())
    },
  }
}

// With the current backend, both channels consume one authoritative policy.
// Local calculation is kept only for compatibility with older API snapshots.
export function createNotificationFeedTracker(startedAt = Date.now()) {
  const fallback = createAlertTracker(startedAt)
  let initialized = false
  const seen = new Set<string>()
  return {
    update(snapshot: AlertRecord, now = Date.now()): AlertEntry[] {
      if (!Array.isArray(snapshot.notification_feed)) return fallback.update(snapshot, now)
      const incoming: AlertEntry[] = []
      for (const entry of snapshot.notification_feed as AlertEntry[]) {
        if (!entry.id || seen.has(entry.id)) continue
        seen.add(entry.id)
        const emitted = parseTimestamp(entry.emitted_at_utc)?.getTime()
        const detected = parseTimestamp(entry.timestamp)?.getTime()
        // The first request can finish after a real new detection. Suppress
        // pre-existing history, but keep notices emitted after this page opened.
        if ((initialized || emitted !== undefined && emitted > startedAt) && notificationIsCurrent(entry, snapshot) && shouldNotifyAlert(entry.record) &&
            emitted !== undefined && emitted >= startedAt && emitted >= now - 60_000 && emitted <= now + 5_000 &&
            detected !== undefined && detected >= now - 60_000 && detected <= now + 5_000) incoming.push(entry)
      }
      initialized = true
      while (seen.size > 2000) seen.delete(seen.values().next().value!)
      return incoming.sort((a, b) => (b.priority || 0) - (a.priority || 0) ||
        (parseTimestamp(b.emitted_at_utc)?.getTime() || 0) - (parseTimestamp(a.emitted_at_utc)?.getTime() || 0))
    },
  }
}
