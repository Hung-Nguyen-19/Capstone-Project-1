import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { AsciiReveal, AsciiSkeleton } from 'ascii-reveal'
import EnterpriseTopologyMap from './EnterpriseTopologyMap'
import { MODEL_LABELS, useChatSession } from './useChatSession'
import AlertNotifications from './AlertNotifications'
import { AlertEntry, alertEntries, newAlertEntries, findingEntries, eventEntry, formatVietnamTime, parseTimestamp, alertDeviceLabel } from './alertData'
import {
  Activity, AlertTriangle, ArrowUpRight, Bot, CalendarDays, Check, ChevronDown, CircleHelp,
  CircleX, Download, ExternalLink, Eye, FileJson, Filter, GitBranch, Globe2,
  Laptop, Layers3, Menu, Moon, Network, RefreshCw, Search, Server, Settings2,
  ShieldAlert, Sparkles, Sun, Terminal, X, Zap,
} from 'lucide-react'

type JsonMap = Record<string, any>
type Theme = 'dark' | 'light'
type Page = 'dashboard' | 'topology' | 'alerts' | 'devices' | 'assistant'

const NAV: { id: Page; label: string; meta: string; icon: typeof Activity }[] = [
  { id: 'dashboard', label: 'Overview', meta: '01', icon: Activity },
  { id: 'topology', label: 'Topology', meta: '02', icon: GitBranch },
  { id: 'alerts', label: 'Alerts', meta: '03', icon: ShieldAlert },
  { id: 'devices', label: 'Devices', meta: '04', icon: Server },
  { id: 'assistant', label: 'Assistant', meta: '05', icon: Bot },
]

function routeFromHash(): Page {
  const candidate = window.location.hash.replace('#/', '').replace('#', '') as Page
  return NAV.some((item) => item.id === candidate) ? candidate : 'dashboard'
}

function useTheme(): [Theme, () => void] {
  const [theme, setTheme] = useState<Theme>(() => {
    const saved = localStorage.getItem('nettopoai-theme') as Theme | null
    if (saved === 'dark' || saved === 'light') return saved
    return window.matchMedia?.('(prefers-color-scheme: light)').matches ? 'light' : 'dark'
  })
  useEffect(() => {
    document.documentElement.dataset.theme = theme
    localStorage.setItem('nettopoai-theme', theme)
  }, [theme])
  return [theme, () => setTheme((value) => value === 'dark' ? 'light' : 'dark')]
}

function useNavigation(): [Page, (page: Page) => void] {
  const [page, setPage] = useState<Page>(routeFromHash)
  useEffect(() => {
    const onPop = () => setPage(routeFromHash())
    window.addEventListener('popstate', onPop)
    window.addEventListener('hashchange', onPop)
    return () => { window.removeEventListener('popstate', onPop); window.removeEventListener('hashchange', onPop) }
  }, [])
  const go = useCallback((next: Page) => {
    if (next === page) return
    window.history.pushState({}, '', `#/${next}`)
    setPage(next)
    window.scrollTo({ top: 0, behavior: 'smooth' })
  }, [page])
  return [page, go]
}

async function getSnapshot(): Promise<JsonMap> {
  const response = await fetch('/api/snapshot', { cache: 'no-store' })
  if (!response.ok) throw new Error(`Snapshot request failed (${response.status})`)
  return response.json()
}

const statusOf = (device: JsonMap) => String(device.status || 'not_observed').toLowerCase() === 'up' ? 'UP' : String(device.status || '').toLowerCase() === 'down' ? 'DOWN' : 'UNKNOWN'
const openIncidents = (snapshot: JsonMap) => ((snapshot.incidents?.incidents || []) as JsonMap[]).filter((item) => ['NEW', 'ONGOING'].includes(String(item.state || '').toUpperCase()))
const incidentRows = (snapshot: JsonMap) => (snapshot.incidents?.incidents || []) as JsonMap[]
const findings = (snapshot: JsonMap) => (snapshot.findings?.findings || []) as JsonMap[]
const displayIp = (device: JsonMap) => device.type === 'host' ? String(device.ip || 'Not observed') : ((device.interfaces || []).map((item: JsonMap) => item.ip_address).filter(Boolean).slice(0, 2).join(', ') || 'Not observed')

function ThemeToggle({ theme, onToggle }: { theme: Theme; onToggle: () => void }) {
  return <button className="theme-toggle" onClick={onToggle} aria-label={`Switch to ${theme === 'dark' ? 'light' : 'dark'} mode`} title={`Switch to ${theme === 'dark' ? 'light' : 'dark'} mode`}>
    <span className="theme-toggle-icon">{theme === 'dark' ? <Moon size={16} /> : <Sun size={16} />}</span>
    <span>{theme === 'dark' ? 'Midnight' : 'Paper'}</span>
    <span className="theme-toggle-switch"><i /></span>
  </button>
}

function Header({ page, go, theme, onToggle, onRefresh, mobileOpen, setMobileOpen }: { page: Page; go: (page: Page) => void; theme: Theme; onToggle: () => void; onRefresh: () => void; mobileOpen: boolean; setMobileOpen: (value: boolean) => void }) {
  return <header className="site-header">
    <div className="header-inner">
      <button className="brand" onClick={() => go('dashboard')} aria-label="Go to overview">
        <span className="brand-mark"><img src="/toponetai-logo.svg" alt="" width={47} height={47} /></span>
        <span className="brand-copy"><strong>TopoNetAI</strong><small>network intelligence</small></span>
      </button>
      <nav className={`main-nav ${mobileOpen ? 'is-open' : ''}`} aria-label="Primary navigation">
        {NAV.map(({ id, label, meta, icon: Icon }) => <button key={id} className={page === id ? 'nav-item active' : 'nav-item'} onClick={() => { go(id); setMobileOpen(false) }}>
          <Icon size={15} strokeWidth={1.8} /><span>{label}</span><em>{meta}</em>
        </button>)}
      </nav>
      <div className="header-actions">
        <span className="live-signal"><i /> live data</span>
        <button className="icon-button" aria-label="Refresh data" title="Refresh data" onClick={onRefresh}><RefreshCw size={16} /></button>
        <ThemeToggle theme={theme} onToggle={onToggle} />
        <button className="menu-button" aria-label="Open navigation" onClick={() => setMobileOpen(!mobileOpen)}>{mobileOpen ? <X size={20} /> : <Menu size={20} />}</button>
      </div>
    </div>
  </header>
}

function SectionLabel({ children, number }: { children: React.ReactNode; number?: string }) {
  return <div className="section-label">{number ? <span className="section-label-number">{number}</span> : <span className="section-label-sigil" aria-hidden="true" />}<b>{children}</b></div>
}

function Signal({ kind = 'neutral', children }: { kind?: 'good' | 'warn' | 'bad' | 'neutral'; children: React.ReactNode }) {
  return <span className={`signal signal-${kind}`}><i />{children}</span>
}

function Metric({ label, value, detail, accent = false, icon: Icon }: { label: string; value: string | number; detail: string; accent?: boolean; icon: typeof Activity }) {
  return <div className={`metric ${accent ? 'metric-accent' : ''}`}>
    <div className="metric-top"><span>{label}</span><Icon size={17} /></div>
    <strong>{value}</strong>
    <small>{detail}</small>
  </div>
}

function Dashboard({ snapshot, go, replayKey }: { snapshot: JsonMap; go: (page: Page) => void; replayKey: number }) {
  const devices = snapshot.devices || []
  const incidents = openIncidents(snapshot)
  const findingRows = findings(snapshot)
  const up = devices.filter((d: JsonMap) => statusOf(d) === 'UP').length
  const down = devices.filter((d: JsonMap) => statusOf(d) === 'DOWN').length
  const health = snapshot.health || {}
  const pipeline = snapshot.pipeline || {}
  // Prefer the five-second live heartbeat.  The full JSON snapshot is merged
  // every 15 seconds, so using it alone makes the displayed time look stale.
  const snapshotTimestamp = snapshot.monitor?.last_update || snapshot.actual?.metadata?.collected_at_utc
  const recent = [...incidents, ...findingRows].slice(0, 5)
  return <main className="page page-dashboard" key={replayKey}>
    <section className="hero editorial-grid">
      <div className="hero-copy">
        <AsciiReveal preset="terminal" duration="fast" origin="top-left" className="eyebrow"><span>TOPONETAI / OBSERVATION LAYER</span></AsciiReveal>
        <AsciiReveal preset="decode" duration="cinematic" origin="top-left" className="hero-title"><h1>See the network<br /><em>as it moves.</em></h1></AsciiReveal>
        <p className="hero-lede">An evidence-first workspace for topology, device health, and operational signals. Read what the snapshot knows — then move with confidence.</p>
        <div className="hero-actions"><button className="button button-primary" onClick={() => go('topology')}>Explore topology <ArrowUpRight size={16} /></button><button className="button button-quiet" onClick={() => go('assistant')}><Terminal size={15} /> Ask the assistant</button></div>
        <div className="hero-meta">
          <span title="Snapshot date and time in Vietnam (UTC+7)">
            <CalendarDays size={16} aria-hidden="true" />
            <span className="hero-meta-label">SNAPSHOT (UTC+7)</span>
            <b>{formatVietnamTime(snapshotTimestamp)}</b>
          </span>
          <span>
            <Layers3 size={16} aria-hidden="true" />
            <span className="hero-meta-label">MODE</span>
            <b>READ-ONLY / GROUNDED</b>
          </span>
        </div>
      </div>
      <div className="hero-visual" aria-label="Network pulse visualization">
        <div className="orbital orbital-one" /><div className="orbital orbital-two" /><div className="orbital orbital-three" />
        <div className="hero-core"><Network size={32} /><span>{devices.length}</span><small>nodes observed</small></div>
        {devices.slice(0, 8).map((device: JsonMap, index: number) => <span className={`orbit-node orbit-node-${index + 1} orbit-type-${String(device.type || 'unknown').toLowerCase()} orbit-state-${statusOf(device).toLowerCase()}`} key={device.name} title={`${device.name} · ${statusOf(device)}`}><i className="orbit-status-dot" />{String(device.name).replaceAll('_', ' ')}</span>)}
        <span className="visual-caption">01 / topology field<br /><b>live from evidence</b></span>
      </div>
    </section>

    <section className="metrics-section"><div className="metrics-head"><SectionLabel number="01">At a glance</SectionLabel><span className="tiny-note">source health <strong className={`text-${String(health.state || 'unknown').toLowerCase()}`}>{health.state || 'UNKNOWN'}</strong></span></div>
      <div className="metrics-grid"><Metric label="Devices observed" value={devices.length} detail={`${up} up / ${down} down / ${Math.max(devices.length - up - down, 0)} unknown`} accent icon={Network} /><Metric label="Active incidents" value={incidents.length} detail={incidents.length ? 'Requires review' : 'No open incidents'} icon={ShieldAlert} /><Metric label="Open findings" value={findingRows.length} detail={snapshot.findings?.overall_status || 'No finding summary'} icon={AlertTriangle} /><Metric label="Pipeline sync" value={pipeline.compare_current && pipeline.monitor_current ? 'aligned' : 'partial'} detail="Compare → findings → monitor" icon={Zap} /></div>
    </section>

    <section className="modules-section"><div className="section-head"><div><SectionLabel number="02">Navigate the signal</SectionLabel><h2>Every surface tells<br /><em>part of the story.</em></h2></div><p>Move from the broad network shape into the exact evidence behind an alert. No invented status, no hidden transformations.</p></div>
      <div className="module-grid">
        <button className="module-card module-wide" onClick={() => go('topology')}><span className="module-index"><span className="module-index-number">02</span><span className="module-index-text">Connection explorer</span></span><div><GitBranch size={24} /><h3>Map the observed network</h3><p>Trace connected interfaces and read the topology as a living graph.</p></div><ArrowUpRight size={18} /></button>
        <button className="module-card" onClick={() => go('alerts')}><span className="module-index"><span className="module-index-number">03</span><span className="module-index-text">Incident workspace</span></span><div><ShieldAlert size={24} /><h3>Investigate signals</h3><p>{incidents.length ? `${incidents.length} open signal${incidents.length === 1 ? '' : 's'} waiting in the ledger.` : 'The incident ledger is clear.'}</p></div><ArrowUpRight size={18} /></button>
        <button className="module-card" onClick={() => go('devices')}><span className="module-index"><span className="module-index-number">04</span><span className="module-index-text">Inventory insights</span></span><div><Server size={24} /><h3>Inspect a device</h3><p>Interfaces, routing, firewall rules, and raw observation data.</p></div><ArrowUpRight size={18} /></button>
        <button className="module-card module-accent" onClick={() => go('assistant')}><span className="module-index"><span className="module-index-number">05</span><span className="module-index-text">Evidence assistant</span></span><div><Bot size={24} /><h3>Ask what is known</h3><p>Grounded answers from the current JSON snapshot only.</p></div><ArrowUpRight size={18} /></button>
      </div>
    </section>

    <section className="lower-grid"><div className="panel signal-ledger"><div className="panel-head"><div><SectionLabel number="03">Signal ledger</SectionLabel><h2>Recent observations</h2></div><button className="text-button" onClick={() => go('alerts')}>View all <ArrowUpRight size={14} /></button></div>{recent.length ? recent.map((item: JsonMap, index: number) => <div className="ledger-row" key={`${item.rule_id || item.field}-${item.device}-${index}`}><span className="ledger-number">0{index + 1}</span><span className="ledger-status"><i /></span><div><strong>{item.device || 'Network scope'}</strong><small>{item.message || item.field || item.rule_id || 'Recorded observation'}</small></div><span className="ledger-code">{item.rule_id || item.state || 'finding'}</span></div>) : <EmptyState icon={Check} title="No open signals" text="The current snapshot contains no active incidents or findings." />}</div>
      <div className="panel data-pulse"><div className="panel-head"><div><SectionLabel number="04">Data pulse</SectionLabel><h2>Source integrity</h2></div><Globe2 size={18} /></div><div className="pulse-state"><span className={`health-ring health-${String(health.state || 'unknown').toLowerCase()}`}><i /></span><div><strong>{health.state || 'UNKNOWN'}</strong><p>{health.reason || 'Snapshot health is not available.'}</p></div></div><div className="pulse-lines"><div><span>Collector</span><b className={snapshot.actual ? 'ok' : 'muted'}>{snapshot.actual ? 'available' : 'missing'}</b></div><div><span>Compare</span><b className={pipeline.compare_current ? 'ok' : 'warn'}>{pipeline.compare_current ? 'aligned' : 'review'}</b></div><div><span>Monitor</span><b className={pipeline.monitor_current ? 'ok' : 'warn'}>{pipeline.monitor_current ? 'aligned' : 'review'}</b></div></div></div>
    </section>
    <section className="review-grid"><div className="panel review-panel"><div className="panel-head"><div><SectionLabel number="05">Rule engine</SectionLabel><h2>Quality of the read</h2></div><FileJson size={18} /></div><div className="rule-summary">{[['Checks', snapshot.findings?.summary?.total_checks], ['Pass', snapshot.findings?.summary?.pass], ['Fail', snapshot.findings?.summary?.fail], ['Warning', snapshot.findings?.summary?.warning], ['Needs review', snapshot.findings?.summary?.needs_review]].map(([label, value]) => <Fact key={String(label)} label={String(label)} value={value ?? '—'} />)}</div></div><div className="panel review-panel"><div className="panel-head"><div><SectionLabel number="06">Baseline review</SectionLabel><h2>Needs verification</h2></div><CircleHelp size={18} /></div>{(snapshot.findings?.needs_review || []).length ? <div className="review-list">{(snapshot.findings.needs_review as JsonMap[]).slice(0, 5).map((item, index) => <div key={`${item.device}-${item.field}-${index}`}><strong className="review-device-name">{item.device || 'Network scope'}</strong><small>{item.field || 'field'} · {item.message || 'requires verification'}</small></div>)}</div> : <EmptyState icon={Check} title="No review queue" text="The current Findings snapshot has no baseline items waiting for verification." />}</div></section>
  </main>
}

function Topology({ snapshot }: { snapshot: JsonMap }) {
  const devices = snapshot.devices || []
  const edges = (snapshot.edges || []) as string[][]
  const [selectedName, setSelectedName] = useState('')
  const selected = devices.find((device: JsonMap) => device.name === selectedName)
  return <main className="page page-topology-enterprise" key="topology">
    <PageIntro eyebrow="02 / topology" title={<>The observed<br /><em>network field.</em></>} text="A relationship map derived from connected interfaces in the current topology snapshot. Select a node to move into its device record." />
    <section className="topology-layout">
      <div className="panel topology-panel">
        <div className="panel-head topology-panel-heading"><div className="topology-heading-main"><span className="topology-heading-icon"><Network size={24} strokeWidth={1.9} /></span><div><span className="topology-heading-eyebrow">Network connection map</span><h2><strong>{devices.length}</strong> devices <span className="topology-title-divider" /> <strong>{edges.length}</strong> links</h2></div></div><span className="topology-heading-live"><i /> {snapshot.monitor?.enabled ? (snapshot.monitor.state === 'live' ? `Live · ${snapshot.monitor.power_interval || 1}s` : 'Chờ dữ liệu EVE') : 'Saved snapshot'}</span></div>
        <LiveStatus snapshot={snapshot} /><div className="topology-canvas"><EnterpriseTopologyMap devices={devices} edges={edges} selectedName={selectedName} onSelect={setSelectedName} /></div>
        {selected && <div className="topology-selection"><SectionLabel>Selected node</SectionLabel><strong>{selected.name}</strong><ConfigRefresh device={selected} /><span>{selected.status_reason || statusOf(selected)} · {displayIp(selected)} · {(selected.interfaces || []).length} connected interfaces</span><button className="text-button" onClick={() => setSelectedName('')}>Clear selection <X size={13} /></button></div>}
      </div>
      <div className="panel topology-legend"><SectionLabel>Read the field</SectionLabel><div className="legend-copy"><p>The graph uses only explicit <code>connected_to</code> relationships from the observed interfaces. Unknown status is intentionally kept distinct from DOWN. Port labels use observed local interface names or the peer's reported port.</p><div className="legend-item"><span className="legend-dot up" /><span><strong>UP</strong><small>Observed as available</small></span></div><div className="legend-item"><span className="legend-dot down" /><span><strong>DOWN</strong><small>Observed as unavailable</small></span></div><div className="legend-item"><span className="legend-dot unknown" /><span><strong>UNKNOWN</strong><small>No reliable status recorded</small></span></div></div><div className="topology-device-list">{devices.slice(0, 8).map((device: JsonMap) => <button key={device.name} className={selectedName === device.name ? 'topology-list-row selected' : 'topology-list-row'} onClick={() => setSelectedName(device.name)}><span className={`status-dot ${statusOf(device).toLowerCase()}`} /><strong className="topology-device-name">{device.name}</strong><small className="topology-device-ip">{displayIp(device)}</small></button>)}</div></div>
    </section>
  </main>
}


const configLabels: Record<string, string> = { pending: 'Chờ thu thập', collecting: 'Đang thu thập', waiting: 'Chờ truy cập', ready: 'Đã cập nhật', saved: 'Cấu hình đã lưu' }
function ConfigRefresh({ device }: { device: JsonMap }) {
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  useEffect(() => { setMessage(''); setBusy(false) }, [device.uid, device.config_updated_at])
  if (!device.uid) return null
  const refreshConfig = async () => {
    setBusy(true)
    try {
      const response = await fetch('/api/devices/refresh-config', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ uid: device.uid }) })
      const result = await response.json()
      if (!response.ok) throw new Error(result.error || 'Không thể yêu cầu cập nhật')
      setMessage('Đã xếp hàng cập nhật riêng thiết bị')
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Không kết nối được máy chủ') }
    finally { setBusy(false) }
  }
  return <div className="live-config-control">
    <button className="button button-outline" disabled={busy || device.config_status === 'collecting'} onClick={refreshConfig}><RefreshCw size={14} /> Cập nhật cấu hình thiết bị này</button>
    <small>{configLabels[device.config_status] || 'Chưa thu thập'}{device.config_updated_at ? ` · ${formatVietnamTime(device.config_updated_at)}` : ''}</small>
    {(message || device.config_error) && <small role="status">{message || device.config_error}</small>}
  </div>
}
function LiveStatus({ snapshot }: { snapshot: JsonMap }) {
  const monitor = snapshot.monitor
  const events = (snapshot.live_events || []).slice(0, 3)
  return <div className="live-status-panel" aria-live="polite">
    <div><b>{monitor?.enabled ? monitor.message : 'Đang xem snapshot đã lưu'}</b><small>Trạng thái: {monitor?.last_update ? formatVietnamTime(monitor.last_update) : 'Chưa nhận dữ liệu trực tiếp'} · Topology: {monitor?.last_topology_update ? formatVietnamTime(monitor.last_topology_update) : 'Chưa đồng bộ'}</small></div>
    {monitor?.topology_error && <p role="status">{monitor.topology_error}</p>}
    {events.length > 0 && <details><summary>Sự kiện gần nhất · {events[0].message}</summary>{events.map((event: JsonMap) => <p key={event.event_id}><b>{formatVietnamTime(event.created_at_utc)}</b> — {event.message}</p>)}</details>}
  </div>
}

function PageIntro({ eyebrow, title, text }: { eyebrow: string; title: React.ReactNode; text: string }) {
  const [step, ...titleParts] = eyebrow.split('/')
  const stepNumber = step.trim()
  const pageName = titleParts.join('/').trim()
  const KickerIcon = stepNumber === '02' ? GitBranch : stepNumber === '03' ? ShieldAlert : stepNumber === '04' ? Server : Bot
  return <section className="page-intro"><div className="page-kicker"><span className="page-kicker-icon"><KickerIcon size={17} strokeWidth={2} /></span><span className="page-kicker-number">{stepNumber}</span><span className="page-kicker-name">{pageName}</span></div><AsciiReveal preset="decode" duration="cinematic" origin="top-left"><h1>{title}</h1></AsciiReveal><p>{text}</p></section>
}

function AlertTime({ entry }: { entry: AlertEntry }) {
  return <span className="alert-timestamp" title={`${entry.timeLabel} in Vietnam time (UTC+7)`}>
    <span className="alert-time-label"><CalendarDays size={13} />{entry.timeLabel} <span>UTC+7</span></span>
    <time dateTime={parseTimestamp(entry.timestamp)?.toISOString()}>{formatVietnamTime(entry.timestamp)}</time>
  </span>
}

function ObservationDetail({ entry, devices, onClose }: { entry: AlertEntry; devices: JsonMap[]; onClose: () => void }) {
  const selected = entry.record
  return <Modal title={selected.rule_id || 'Observation detail'} onClose={onClose}>
    <div className="detail-grid">
      <span>Incident ID</span><strong>{selected.incident_id || 'Finding'}</strong>
      <span>Device</span><strong>{alertDeviceLabel(selected, devices)}</strong>
      {selected.device_uid && <><span>Node UID</span><strong>{selected.device_uid}</strong></>}
      {selected.mac_address && <><span>MAC</span><strong>{selected.mac_address}</strong></>}
      <span>State</span><strong>{selected.state === 'RESOLVED' ? 'Solved' : selected.state || selected.event_type || 'FINDING'}</strong>
      <span>Severity</span><strong>{selected.severity || 'not specified'}</strong>
      <span>{entry.timeLabel} (UTC+7)</span><strong>{formatVietnamTime(entry.timestamp)}</strong>
      {selected.last_seen_utc && <><span>Last seen (UTC+7)</span><strong>{formatVietnamTime(selected.last_seen_utc)}</strong></>}
      {selected.resolved_at_utc && <><span>Solved (UTC+7)</span><strong>{formatVietnamTime(selected.resolved_at_utc)}</strong></>}
      {selected.evidence_at_utc && <><span>Evidence observed (UTC+7)</span><strong>{formatVietnamTime(selected.evidence_at_utc)}</strong></>}
      <span>Occurrences</span><strong>{selected.occurrence_count ?? '—'}</strong>
      <span>Message</span><strong>{selected.message || selected.field || 'No message recorded'}</strong>
      <span>Expected</span><strong>{JSON.stringify(selected.expected ?? '—')}</strong>
      <span>Actual</span><strong>{JSON.stringify(selected.actual ?? '—')}</strong>
    </div>
    <p className="raw-evidence-note">Source JSON · original UTC timestamps</p>
    <pre className="json-block">{JSON.stringify(selected, null, 2)}</pre>
  </Modal>
}

function Alerts({ snapshot, onSelect }: { snapshot: JsonMap; onSelect: (entry: AlertEntry) => void }) {
  const [query, setQuery] = useState('')
  const [state, setState] = useState('ALL')
  const [scope, setScope] = useState('current')
  const source = useMemo<JsonMap>(() => scope === 'archived' ? { incidents: snapshot.archived_incidents || {} } : snapshot, [scope, snapshot])
  const rows = useMemo(() => (state === 'FINDING' ? findingEntries(source) : state === 'NEW' && scope === 'current'
    ? newAlertEntries(source) : alertEntries(source)).filter(({ record: item }) =>
    `${item.incident_id || ''} ${item.device || ''} ${item.device_uid || ''} ${item.mac_address || ''} ${item.rule_id || ''} ${item.message || ''} ${item.field || ''}`.toLowerCase().includes(query.toLowerCase()) &&
    (state === 'ALL' || state === 'NEW' && scope === 'current' || String(item.state || 'FINDING').toUpperCase() === state)), [source, query, state, scope])
  const download = () => {
    const fields = ['incident_id', 'state', 'device', 'field', 'severity', 'rule_id', 'message', 'created_at_utc', 'first_seen_utc', 'last_seen_utc', 'resolved_at_utc']
    const csv = [['time_vietnam_utc_plus_7', ...fields].join(','), ...rows.map((entry) =>
      [formatVietnamTime(entry.timestamp), ...fields.map((field) => field === 'device' ? alertDeviceLabel(entry.record, snapshot.devices || []) : field === 'state' && entry.record[field] === 'RESOLVED' ? 'SOLVED' : entry.record[field] ?? '')].map((value) => `"${String(value).replaceAll('"', '""')}"`).join(','))].join('\n')
    const url = URL.createObjectURL(new Blob(['\uFEFF', csv], { type: 'text/csv;charset=utf-8' }))
    const link = document.createElement('a'); link.href = url; link.download = 'nettopoai_incidents.csv'; link.click(); URL.revokeObjectURL(url)
  }
  const eventRows = [...(source.live_events || []).filter((event: JsonMap) => !['CONFIG_UPDATED', 'CONFIG_ROUND_COMPLETED'].includes(event.event_type)).map((event: JsonMap) => eventEntry(event)),
    ...(source.incidents?.recent_events || []).map((event: JsonMap) => eventEntry(event, 'incident-event'))]
    .sort((a: AlertEntry, b: AlertEntry) => (parseTimestamp(b.timestamp)?.getTime() || 0) - (parseTimestamp(a.timestamp)?.getTime() || 0)) as AlertEntry[]
  return <main className="page">
    <PageIntro eyebrow="03 / alert ledger" title={<>Signals deserve<br /><em>an answer.</em></>} text="Review new, ongoing and solved incidents. Collection failures are listed separately, with their recorded times." />
    <section className="panel alerts-panel">
      <div className="toolbar">
        <label className="search-field"><Search size={16} /><input value={query} onChange={(event) => setQuery(event.target.value)} placeholder="Search device, rule, message…" /></label>
        {snapshot.alert_source === 'live' && <label className="select-field"><select aria-label="Alert source" value={scope} onChange={(event) => { setScope(event.target.value); setState('ALL') }}><option value="current">Current monitoring</option><option value="archived">Archived history</option></select><ChevronDown size={14} /></label>}
        <label className="select-field"><Filter size={15} /><select value={state} onChange={(event) => setState(event.target.value)}><option value="ALL">All states</option><option value="NEW">New</option><option value="ONGOING">Ongoing</option><option value="RESOLVED">Solved</option><option value="COLLECTION_ERROR">Collection errors</option></select><ChevronDown size={14} /></label>
        <button className="button button-outline" onClick={download}><Download size={15} /> Export CSV</button>
      </div>
      <div className="alerts-summary"><strong>{rows.length}</strong><span>visible records / {openIncidents(source).length} active incidents / {incidentRows(source).filter((row) => row.state === 'RESOLVED').length} solved</span></div>
      {scope === 'archived' && <p className="alerts-archive-note">Archived manual monitoring records. These are historical states, not the current network status.</p>}
      <div className="alerts-timezone"><CalendarDays size={14} />All times in Vietnam · UTC+7</div>
      <div className="alert-list">{rows.length ? rows.map((entry) => {
        const row = entry.record
        return <button className="alert-row" key={entry.id} onClick={() => onSelect(entry)}>
          <span className={`severity severity-${String(row.severity || 'info').toLowerCase()}`}><i /></span>
          <div className="alert-copy"><strong>{alertDeviceLabel(row, snapshot.devices || [])}</strong><p>{row.message || row.field || 'Recorded finding'}</p><span className="alert-rule">{row.rule_id ? `${row.rule_id} · ` : ''}{row.state === 'RESOLVED' ? 'Solved' : row.state === 'COLLECTION_ERROR' ? 'Collection error' : row.state || 'finding'}</span></div>
          <AlertTime entry={entry} /><ArrowUpRight className="alert-open-icon" size={16} />
        </button>
      }) : <EmptyState icon={Search} title="No matching records" text="Try a broader search or reset the state filter." />}</div>
      <div className="event-history"><SectionLabel>Event history</SectionLabel>{eventRows.length ? eventRows.slice(0, 12).map(({ id, record: event, timestamp }) =>
        <div key={id}><span className={`event-state event-state-${String(event.event_type || 'event').toLowerCase().replace(/[^a-z0-9_-]/g, '')}`}>{event.event_type === 'RESOLVED' ? 'Solved' : event.event_type || 'event'}</span><strong className="event-device">{alertDeviceLabel(event, snapshot.devices || [])}</strong><small title={String(event.incident_id || '—')}>{event.message || event.detail?.message || event.incident_id || '—'} · {formatVietnamTime(timestamp)} (UTC+7)</small></div>
      ) : <p>No event history is available in the current incident source.</p>}</div>
    </section>
  </main>
}

function Devices({ snapshot }: { snapshot: JsonMap }) {
  const devices = snapshot.devices || []
  const [selectedName, setSelectedName] = useState(String(devices[0]?.name || ''))
  const [group, setGroup] = useState('ALL')
  const filtered = devices.filter((device: JsonMap) => group === 'ALL' || (group === 'ROUTER' && ['router', 'l3_switch'].includes(device.type)) || (group === 'SWITCH' && device.type === 'l2_switch') || (group === 'FIREWALL' && device.type === 'firewall') || (group === 'HOST' && device.type === 'host'))
  const selected = devices.find((device: JsonMap) => device.name === selectedName) || filtered[0]
  useEffect(() => { if (filtered.length && !filtered.some((device: JsonMap) => device.name === selectedName)) setSelectedName(filtered[0].name) }, [filtered, selectedName])
  const incidents = selected ? [...openIncidents(snapshot), ...findings(snapshot)].filter((item) => String(item.device || '').toLowerCase() === String(selected.name).toLowerCase()) : []
  return <main className="page"><PageIntro eyebrow="04 / device records" title={<>Look closer at<br /><em>the machinery.</em></>} text="Browse the observed inventory, then inspect the interfaces, routing, security rules, and evidence retained for each device." /><section className="device-layout"><div className="panel device-list-panel"><div className="panel-head"><div><SectionLabel>Inventory</SectionLabel><h2>{filtered.length} devices</h2></div><label className="select-field compact"><Layers3 size={14} /><select value={group} onChange={(event) => setGroup(event.target.value)}><option value="ALL">All devices</option><option value="ROUTER">Router / L3</option><option value="SWITCH">Switch L2</option><option value="FIREWALL">Firewall</option><option value="HOST">VPC / Server</option></select><ChevronDown size={13} /></label></div><div className="device-list">{filtered.map((device: JsonMap) => <button key={device.name} className={selected?.name === device.name ? 'device-list-row selected' : 'device-list-row'} onClick={() => setSelectedName(device.name)}><span className={`status-dot ${statusOf(device).toLowerCase()}`} /><span><strong>{device.name}</strong><small>{device.type || 'unknown'} · {displayIp(device)}</small></span><ArrowUpRight size={14} /></button>)}</div></div>{selected ? <div className="panel device-detail"><div className="device-detail-head"><div><SectionLabel>Selected device</SectionLabel><h2>{selected.name}</h2><ConfigRefresh device={selected} /><p>{selected.os || selected.type || 'Observed node'} · {displayIp(selected)}</p></div><Signal kind={statusOf(selected) === 'UP' ? 'good' : statusOf(selected) === 'DOWN' ? 'bad' : 'neutral'}>{statusOf(selected)}</Signal></div><div className="device-stats"><div><span>Interfaces</span><strong>{(selected.interfaces || []).length}</strong></div><div><span>Open issues</span><strong>{incidents.length}</strong></div><div><span>OSPF</span><strong>{selected.ospf?.collection_status || '—'}</strong></div></div><DetailSection title="Interfaces / VLAN" icon={Network}>{(selected.interfaces || []).length ? <div className="mini-table"><div className="mini-table-head"><span>Name</span><span>Address</span><span>State / link</span></div>{(selected.interfaces || []).map((item: JsonMap, index: number) => <div key={`${item.name}-${index}`}><div className="mini-table-row"><span>{item.name || item.interface || 'interface'}</span><span>{item.ip_address || '—'}</span><span>{item.connected_to || item.status || '—'}</span></div>{(item.sub_interfaces || []).map((sub: JsonMap, subIndex: number) => <div className="mini-table-row sub-row" key={`${item.name}-sub-${subIndex}`}><span>↳ VLAN {sub.vlan_id || '—'}</span><span>{sub.ip_address || '—'}</span><span>{sub.status || '—'}</span></div>)}</div>)}</div> : <EmptyState icon={Network} title="No interface records" text="The current snapshot did not include interface details." />}{selected.type === 'host' && <div className="device-host-meta"><span>Gateway <b>{selected.gateway || 'Not observed'}</b></span><span>Subnet <b>{selected.subnet || 'Not observed'}</b></span></div>}</DetailSection><DetailSection title="Routing & OSPF" icon={GitBranch}><div className="fact-grid"><Fact label="Static routes" value={(selected.static_routes || []).length} /><Fact label="OSPF neighbors" value={(selected.ospf?.neighbors || []).length} /><Fact label="OSPF routes" value={(selected.ospf?.routes || []).length} /><Fact label="Collection" value={selected.ospf?.collection_status || '—'} /></div><RecordTable title="Static routes" rows={selected.static_routes} fields={['destination', 'next_hop', 'gateway', 'interface']} /><RecordTable title="OSPF neighbors" rows={selected.ospf?.neighbors} fields={['router_id', 'state', 'address', 'interface']} /><RecordTable title="OSPF routes" rows={selected.ospf?.routes} fields={['route_code', 'destination', 'next_hop', 'metric']} /></DetailSection><DetailSection title="Firewall / NAT" icon={Settings2}><RecordTable title="Firewall rules" rows={selected.firewall_rules} fields={['interface', 'action', 'protocol', 'source', 'destination', 'destination_ports']} /><RecordTable title="Outbound NAT" rows={selected.nat_rules?.outbound_rules} fields={['interface', 'source', 'translation']} /><RecordTable title="PAT / port forward" rows={selected.nat_rules?.port_forward_pat} fields={['interface', 'protocol', 'destination', 'external_port', 'target_ip', 'target_port']} /></DetailSection><DetailSection title="Current issues" icon={ShieldAlert}>{incidents.length ? <div className="issue-list">{incidents.map((item, index) => <div key={`${item.rule_id}-${index}`}><strong>{item.rule_id || 'finding'}</strong><span>{item.message || item.field || 'Recorded issue'}</span></div>)}</div> : <EmptyState icon={Check} title="No linked open issues" text="No active incident or finding is linked to this device." />}</DetailSection><DetailSection title="Raw observation" icon={FileJson}><pre className="json-block compact-json">{JSON.stringify(selected, null, 2)}</pre></DetailSection></div> : <EmptyState icon={Server} title="No device selected" text="Choose a device from the inventory." />}</section></main>
}

function DetailSection({ title, icon: Icon, children }: { title: string; icon: typeof Network; children: React.ReactNode }) { return <section className="detail-section"><div className="detail-section-head"><Icon size={16} /><h3>{title}</h3></div>{children}</section> }
function Fact({ label, value }: { label: string; value: string | number }) { return <div className="fact"><span>{label}</span><strong>{value}</strong></div> }
function RecordTable({ title, rows, fields }: { title: string; rows: JsonMap[] | undefined; fields: string[] }) {
  if (!rows?.length) return null
  return <div className="record-block">
    <h4>{title}</h4>
    <div className="record-table-scroll" role="region" aria-label={`${title} — cuộn ngang để xem đủ các cột`} tabIndex={0}>
      <table className="record-table" style={{ minWidth: `${Math.max(560, fields.length * 175)}px` }}>
        <thead><tr>{fields.map((field) => <th key={field} scope="col">{field.replaceAll('_', ' ')}</th>)}</tr></thead>
        <tbody>{rows.slice(0, 30).map((row, index) => <tr key={`${title}-${index}`}>{fields.map((field) => {
          const value = typeof row[field] === 'object' ? JSON.stringify(row[field]) : String(row[field] ?? '—')
          return <td key={field} title={value}>{value}</td>
        })}</tr>)}</tbody>
      </table>
    </div>
  </div>
}

function Assistant({ snapshot, chat }: { snapshot: JsonMap; chat: ReturnType<typeof useChatSession> }) {
  const { messages, prompt, setPrompt, busy, storageError, ask, provider, selectProvider } = chat
  const chatScroll = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const box = chatScroll.current
    if (box) box.scrollTop = box.scrollHeight
  }, [messages, busy])
  const suggestions = ['Thiết bị nào đang DOWN trên EVE?', 'Kiểm tra trạng thái các cổng của BO3.',
    'Sw1 đã bật lại chưa? Các cổng hiện UP, DOWN hay UNKNOWN?',
    'Có cảnh báo VPC hoặc end device lạ ngoài baseline không?',
    'Cấu hình hiện tại có sai lệch nào so với baseline?',
    'Phân tích các cảnh báo mới nhất và gợi ý cách kiểm tra.']
  return <main className="page">
    <PageIntro eyebrow="05 / realtime assistant" title={<>Ask about the<br /><em>observed network.</em></>} text="Ask about live status, configuration, rule findings, and incidents. Relevant troubleshooting references are retrieved from the RAG catalog." />
    <section className="assistant-layout">
      <div className="panel chat-panel">
        <div className="chat-head"><div><SectionLabel>{MODEL_LABELS[provider]}</SectionLabel><h2>TopoNetAI assistant</h2></div>
          <fieldset className="chat-model-picker" disabled={busy}><legend>Answer with</legend>
            <label><input type="radio" name="assistant-provider" value="openai" checked={provider === 'openai'} onChange={() => selectProvider('openai')} />OpenAI</label>
            <label><input type="radio" name="assistant-provider" value="qwen" checked={provider === 'qwen'} onChange={() => selectProvider('qwen')} />Qwen</label>
          </fieldset>
        </div>
        {provider === 'qwen' && snapshot.llm_providers?.qwen?.enabled === false && <p className="chat-provider-note">Qwen is not configured yet. Add its server URL, model ID and API token in .env.</p>}
        {storageError && <p role="alert">{storageError}</p>}
        <div ref={chatScroll} className="chat-messages" role="log" aria-label="Conversation history">
          {!messages.length && <p>Ask about configuration, devices, ports, or OSPF. Each question reads the latest available observations.</p>}
          {messages.map((message, index) => <div className={`chat-message ${message.role}`} key={index}>
            <span className="chat-avatar">{message.role === 'assistant' ? <Bot size={15} /> : <Eye size={15} />}</span>
            <div role={message.error ? 'alert' : undefined}>
              {message.role === 'assistant' && <small className="chat-model-label" title={message.model}>{MODEL_LABELS[message.provider || 'openai']}</small>}
              {message.text.split('\n').map((line, i) => <p key={i}>{line.replaceAll('**', '')}</p>)}
              {message.role === 'assistant' && !message.error && !!message.rag_hits?.length &&
                <p className="chat-rag-sources">RAG references: {message.rag_hits.map((hit) => hit.rule_id).join(', ')}</p>}
            </div>
          </div>)}
          {busy && <div className="chat-message assistant"><span className="chat-avatar"><Bot size={15} /></span><div className="typing"><i /><i /><i /></div></div>}
        </div>
        <form className="chat-form" onSubmit={(event) => { event.preventDefault(); void ask() }}>
          <input value={prompt} onChange={(event) => setPrompt(event.target.value)} placeholder="Ask about the current network…" aria-label="Ask the assistant" />
          <button className="button button-primary" type="submit" disabled={busy || !prompt.trim()}><Sparkles size={15} /> Ask</button>
        </form>
      </div>
      <aside className="panel assistant-aside">
        <SectionLabel>Suggested questions</SectionLabel><div className="suggestions">{suggestions.map((item) => <button key={item} disabled={busy} onClick={() => void ask(item)}>{item}<ArrowUpRight size={14} /></button>)}</div>
        <div className="assistant-note"><CircleHelp size={16} /><p>Answers use the relevant live observations, collected configuration, rule findings, incidents, and RAG references. Conversation history is saved in this browser.</p></div>
      </aside>
    </section>
  </main>
}

function EmptyState({ icon: Icon, title, text }: { icon: typeof Search; title: string; text: string }) { return <div className="empty-state"><Icon size={20} /><strong>{title}</strong><p>{text}</p></div> }
function Modal({ title, onClose, children }: { title: string; onClose: () => void; children: React.ReactNode }) {
  const dialog = useRef<HTMLDivElement>(null)
  const close = useRef(onClose)
  close.current = onClose
  useEffect(() => {
    const previousFocus = document.activeElement as HTMLElement | null
    const previousOverflow = document.body.style.overflow
    const previousPadding = document.body.style.paddingRight
    const scrollbar = window.innerWidth - document.documentElement.clientWidth
    document.body.style.overflow = 'hidden'
    if (scrollbar > 0) document.body.style.paddingRight = `${scrollbar}px`
    dialog.current?.focus({ preventScroll: true })
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') { event.preventDefault(); close.current(); return }
      if (event.key !== 'Tab') return
      const elements = dialog.current?.querySelectorAll<HTMLElement>('button, [href], input, select, textarea, [tabindex="0"]')
      if (!elements?.length) { event.preventDefault(); return }
      const first = elements[0], last = elements[elements.length - 1]
      if (event.shiftKey && (document.activeElement === first || document.activeElement === dialog.current)) { event.preventDefault(); last.focus() }
      else if (!event.shiftKey && (document.activeElement === last || document.activeElement === dialog.current)) { event.preventDefault(); first.focus() }
    }
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.body.style.overflow = previousOverflow
      document.body.style.paddingRight = previousPadding
      document.removeEventListener('keydown', onKeyDown)
      if (previousFocus?.isConnected) previousFocus.focus({ preventScroll: true })
    }
  }, [])
  return createPortal(<div className="modal-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) onClose() }}>
    <div className="modal" ref={dialog} role="dialog" aria-modal="true" aria-label={title} tabIndex={-1}>
      <div className="modal-head"><h2>{title}</h2><button className="icon-button" onClick={onClose} aria-label="Close dialog"><X size={16} /></button></div>
      <div className="modal-body">{children}</div>
    </div>
  </div>, document.body)
}

export default function App() {
  const chat = useChatSession()
  const [page, go] = useNavigation()
  const [theme, toggleTheme] = useTheme()
  const [snapshot, setSnapshot] = useState<JsonMap | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [replayKey, setReplayKey] = useState(0)
  const [mobileOpen, setMobileOpen] = useState(false)
  const [selectedAlert, setSelectedAlert] = useState<AlertEntry | null>(null)
  const liveRevision = useRef<string>('')
  useEffect(() => {
    let cancelled = false
    let timer: ReturnType<typeof setTimeout>
    let controller: AbortController | undefined
    const poll = async () => {
      controller = new AbortController()
      const timeout = setTimeout(() => controller?.abort(), 8000)
      try {
        const response = await fetch(`/api/live?revision=${encodeURIComponent(liveRevision.current)}`, { cache: 'no-store', signal: controller.signal })
        if (!response.ok) throw new Error('Live endpoint unavailable')
        const live = await response.json()
        // Reload the complete read-only snapshot every poll. The API overlays
        // the current EVE runtime state, so a node stopped in EVE is visible
        // immediately instead of waiting for the old 60-second refresh.
        const fresh = await getSnapshot()
        if (!cancelled) {
          setSnapshot(fresh)
          liveRevision.current = String(live.monitor?.config_revision ?? '')
        }
      } catch {
        if (!cancelled) setSnapshot((previous) => previous ? { ...previous,
          monitor: { ...previous.monitor, state: 'error', message: 'Mất kết nối máy chủ giám sát; trạng thái chưa xác định' },
          devices: (previous.devices || []).map((d: JsonMap) => ({ ...d, status: 'unknown', power_status: 'unknown', status_reason: 'Mất kết nối máy chủ giám sát',
            interfaces: (d.interfaces || []).map((p: JsonMap) => ({ ...p, status: 'unknown' })) })) } : previous)
      } finally {
        clearTimeout(timeout)
        if (!cancelled) timer = setTimeout(poll, 1000)
      }
    }
    timer = setTimeout(poll, 250)
    return () => { cancelled = true; clearTimeout(timer); controller?.abort() }
  }, [])
  const refresh = useCallback(() => { liveRevision.current = ''; setLoading(true); setError(''); getSnapshot().then(setSnapshot).catch((reason) => setError(reason instanceof Error ? reason.message : 'Unable to load snapshot')).finally(() => setLoading(false)); setReplayKey((value) => value + 1) }, [])
  useEffect(() => { refresh() }, [refresh])
  return <div className="app-shell"><Header page={page} go={go} theme={theme} onToggle={toggleTheme} onRefresh={refresh} mobileOpen={mobileOpen} setMobileOpen={setMobileOpen} /><div className="main-shell">{loading && !snapshot ? <LoadingScreen /> : error && !snapshot ? <ErrorScreen error={error} retry={refresh} /> : snapshot ? <AsciiReveal key={`${page}-${replayKey}`} preset={page === 'assistant' ? 'dither' : 'decode'} duration="fast" lazy loading={false} className="page-transition"><>{page === 'dashboard' && <Dashboard snapshot={snapshot} go={go} replayKey={replayKey} />}{page === 'topology' && <Topology snapshot={snapshot} />}{page === 'alerts' && <Alerts snapshot={snapshot} onSelect={setSelectedAlert} />}{page === 'devices' && <Devices snapshot={snapshot} />}{page === 'assistant' && <Assistant snapshot={snapshot} chat={chat} />}</></AsciiReveal> : null}</div><AlertNotifications snapshot={snapshot} onView={setSelectedAlert} />{selectedAlert && <ObservationDetail entry={selectedAlert} devices={snapshot?.devices || []} onClose={() => setSelectedAlert(null)} />}</div>
}

function LoadingScreen() { return <main className="loading-screen"><AsciiSkeleton variant="terminal" lines={2} className="loading-glyph" /><span>Reading the observation layer…</span><div className="loading-rule" /></main> }
function ErrorScreen({ error, retry }: { error: string; retry: () => void }) { return <main className="error-screen"><CircleX size={26} /><h1>Snapshot unavailable.</h1><p>{error}</p><button className="button button-primary" onClick={retry}><RefreshCw size={15} /> Retry</button></main> }

