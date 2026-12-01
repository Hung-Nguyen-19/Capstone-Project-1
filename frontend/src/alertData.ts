export type AlertRecord = Record<string, any>
export type AlertEntry = {
  id: string
  record: AlertRecord
  timestamp?: string
  timeLabel: 'Detected' | 'Evaluated' | 'Last confirmed'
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
  return JSON.stringify([record.rule_id || '', String(record.device || '').toLowerCase(), record.field || ''])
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
  'CONFIG_UPDATED', 'CONFIG_ROUND_COMPLETED', 'DEVICE_ADDED', 'DEVICE_RENAMED', 'LINKS_CHANGED',
  'DEVICE_UP', 'PORT_UP', 'LINK_UP', 'SOURCE_RECOVERED', 'RESOLVED', 'RECOVERED', 'OBSERVED', 'ONGOING',
])
const importantEvents = new Set(['DEVICE_DOWN', 'PORT_DOWN', 'LINK_DOWN', 'DEVICE_REMOVED', 'SOURCE_LOST'])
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
  const entries: AlertEntry[] = (snapshot.live_events || []).map((record: AlertRecord) => eventEntry(record))
  const linked = new Set((snapshot.incidents?.incidents || []).filter((record: AlertRecord) => ['NEW', 'ONGOING'].includes(record.state)).map(issueKey))
  entries.push(...findingEntries(snapshot).filter(({ record }) => !linked.has(issueKey(record))))
  entries.push(...(snapshot.incidents?.incidents || []).map((record: AlertRecord) => ({
    id: `incident:${record.incident_id || issueKey(record)}`, record,
    timestamp: recordTimestamp(record), timeLabel: 'Detected' as const,
  })))
  return entries.sort((a, b) => (parseTimestamp(b.timestamp)?.getTime() || 0) - (parseTimestamp(a.timestamp)?.getTime() || 0))
}

// Keep this tracker outside page components so navigation never replays alerts.
// A first snapshot is a silent baseline; delayed history and reconnect backlogs
// older than one minute are never presented as new real-time notifications.
export function createAlertTracker(startedAt = Date.now()) {
  let initialized = false
  let previousIssues = new Map<string, number>()
  let previousIncidents = new Map<string, { state: string; priority: number }>()
  const seen = new Set<string>()
  const lastNotified = new Map<string, number>()
  const sessionStart = Math.floor(startedAt / 1000) * 1000
  return {
    update(snapshot: AlertRecord, now = Date.now()): AlertEntry[] {
      const events = [
        ...(snapshot.live_events || []).map((record: AlertRecord) => eventEntry(record)),
        ...(snapshot.incidents?.recent_events || [])
          .filter((record: AlertRecord) => ['NEW', 'REOPENED', 'ESCALATED', 'RESOLVED'].includes(record.event_type))
          .map((record: AlertRecord) => {
            const incident = (snapshot.incidents?.incidents || []).find((item: AlertRecord) => item.incident_id === record.incident_id)
            return eventEntry({ ...incident, ...record, state: record.event_type,
              severity: record.detail?.severity || record.detail?.to || incident?.severity,
              message: record.detail?.message || incident?.message || record.message || record.event_type }, 'incident-event')
          }),
      ] as AlertEntry[]
      const representedIncidents = new Set(events.filter((entry) => !seen.has(entry.id) && shouldNotifyAlert(entry.record))
        .map(({ record }) => record.incident_id).filter(Boolean))
      const incidents = snapshot.incidents?.incidents || []
      const activeIssueKeys = new Set<string>(incidents.filter((record: AlertRecord) => ['NEW', 'ONGOING'].includes(record.state) && shouldNotifyAlert(record)).map(issueKey))
      const currentIncidents = new Map<string, { state: string; priority: number }>()
      for (const record of incidents) {
        const id = record.incident_id || issueKey(record)
        const priority = notificationPriority(record)
        currentIncidents.set(id, { state: record.state, priority })
        const previous = previousIncidents.get(id)
        if (['NEW', 'ONGOING'].includes(record.state) && (!previous || previous.state === 'RESOLVED' || priority > previous.priority) && !representedIncidents.has(id)) {
          events.push({ id: `incident:${id}:${record.reopen_count || 0}:${record.first_seen_utc}:${priority}`,
            record, timestamp: previous ? (record.updated_at_utc || record.last_seen_utc) : recordTimestamp(record), timeLabel: 'Detected' })
        }
      }
      const currentIssues = new Map<string, number>()
      for (const entry of findingEntries(snapshot)) {
        const key = issueKey(entry.record)
        const priority = notificationPriority(entry.record)
        if (!currentIssues.has(key) && (!previousIssues.has(key) || priority > previousIssues.get(key)!) && !activeIssueKeys.has(key)) {
          // Findings have no persistent event ID. Notify once per appearance,
          // or severity escalation, not on every regenerated document.
          events.push({ ...entry, id: `finding:${key}:${entry.timestamp}:${priority}` })
        }
        if (!currentIssues.has(key)) currentIssues.set(key, priority)
      }
      previousIssues = currentIssues
      previousIncidents = currentIncidents
      const fresh: AlertEntry[] = []
      for (const entry of events) {
        if (seen.has(entry.id)) continue
        seen.add(entry.id)
        const at = parseTimestamp(entry.timestamp)?.getTime()
        if (initialized && shouldNotifyAlert(entry.record) && at !== undefined && at >= sessionStart && at >= now - 60_000 && at <= now + 5_000) {
          fresh.push(entry)
          lastNotified.set(issueKey(entry.record), now)
        }
      }
      // Persistent problems need reminders even though repeated evaluation is
      // not a new incident. Require a live source and still-valid evidence.
      const active = [
        ...incidents.filter((record: AlertRecord) => ['NEW', 'ONGOING'].includes(record.state)).map((record: AlertRecord) => ({
          id: `incident:${record.incident_id || issueKey(record)}`, record,
          timestamp: record.last_seen_utc || recordTimestamp(record), timeLabel: 'Last confirmed' as const,
        })),
        ...findingEntries(snapshot).filter(({ record }) => !activeIssueKeys.has(issueKey(record))).map((entry) => ({
          ...entry, timestamp: snapshot.live_findings?.generated_at_utc || snapshot.findings?.generated_at_utc || entry.timestamp,
          timeLabel: 'Last confirmed' as const,
        })),
      ]
      const activeKeys = new Set<string>()
      for (const entry of active) {
        if (!shouldNotifyAlert(entry.record)) continue
        const key = issueKey(entry.record)
        activeKeys.add(key)
        const previous = lastNotified.get(key)
        if (previous === undefined) { lastNotified.set(key, now); continue }
        const priority = notificationPriority(entry.record)
        const interval = priority >= 3 ? 60_000 : 120_000
        const confirmed = parseTimestamp(entry.timestamp)?.getTime()
        const maxAge = Math.max(60_000, Number(snapshot.monitor?.full_config_interval || 180) * 2000)
        if (initialized && snapshot.monitor?.state === 'live' && snapshot.incidents?.monitor?.safe_to_process !== false &&
            confirmed !== undefined && confirmed <= now + 5_000 && confirmed >= now - maxAge && now - previous >= interval) {
          fresh.push({ ...entry, id: `reminder:${key}:${now}`, notificationKind: 'reminder' })
          lastNotified.set(key, now)
        }
      }
      for (const key of lastNotified.keys()) if (!activeKeys.has(key)) lastNotified.delete(key)
      initialized = true
      while (seen.size > 4000) seen.delete(seen.values().next().value!)
      return fresh.sort((a, b) => notificationPriority(b.record) - notificationPriority(a.record) ||
        Number(a.notificationKind === 'reminder') - Number(b.notificationKind === 'reminder') ||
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
        if (initialized && emitted !== undefined && emitted >= startedAt && emitted >= now - 60_000 && emitted <= now + 5_000) incoming.push(entry)
      }
      initialized = true
      while (seen.size > 2000) seen.delete(seen.values().next().value!)
      return incoming.sort((a, b) => (b.priority || 0) - (a.priority || 0) ||
        Number(a.notificationKind === 'reminder') - Number(b.notificationKind === 'reminder') ||
        (parseTimestamp(b.emitted_at_utc)?.getTime() || 0) - (parseTimestamp(a.emitted_at_utc)?.getTime() || 0))
    },
  }
}
