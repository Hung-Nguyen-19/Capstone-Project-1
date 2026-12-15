/**
 * NetTopoAI — Page 02 ONLY.
 * Presentation layer: NEVER alters devices, edges, source/target IDs, or monitoring data.
 * All 17 observed edges come from snapshot.edges. Ports are extracted only from
 * observed interface fields and connected_to labels, never assigned by layout.
 */
import { useMemo, useState } from 'react'
import './enterprise-topology.css'

type Item = Record<string, any>
type DevicePoint = { device: Item; x: number; y: number }
type WireState = 'up' | 'down' | 'unknown'
type Connection = { local: string | null; remote: string | null; state: WireState; source: string } | null

type EdgeView = {
  from: string; to: string; a: DevicePoint; b: DevicePoint;
  portA: string | null; portB: string | null; originA: string; originB: string;
  state: WireState; portStateA: WireState; portStateB: WireState;
}

const W = 1670
const H = 1035

/** Only DISPLAY positions: these are not network connections. */
export const PREFERRED_POSITIONS: Record<string, [number, number]> = {
  FW_external: [330, 174],
  Core_Switch: [330, 353],
  Server_Farm: [127, 353],
  FW_internal: [330, 551],
  HS: [330, 698],
  VPC_IT: [104, 900],
  VPC_KT: [330, 900],
  VPC_GUESS: [556, 900],
  Router_Center: [741, 353],
  BO1: [1022, 225], Sw1: [1261, 225], VPC1: [1500, 225],
  BO2: [1022, 435], Sw2: [1261, 435], VPC2: [1500, 435],
  BO3: [1022, 645], Sw3: [1261, 645], VPC3: [1500, 645],
}

const alias = (name: string) => {
  const key = String(name || '').trim().toLowerCase().replace(/[\s-]+/g, '_')
  if (key === 'it') return 'vpc_it'
  if (key === 'kt') return 'vpc_kt'
  if (key === 'guess' || key === 'guest' || key === 'vpc_guest') return 'vpc_guess'
  return key
}

const preferredPositionsByAlias = new Map(
  Object.entries(PREFERRED_POSITIONS).map(([name, position]) => [alias(name), position]),
)

const parsePeer = (text: unknown): { peer: string; port: string | null } => {
  if (typeof text !== 'string') return { peer: '', port: null }
  const value = text.trim()
  const result = /^(.*?)\s*\(([^()]*)\)\s*$/.exec(value)
  if (!result) return { peer: value, port: null }
  return { peer: result[1].trim(), port: result[2].trim() || null }
}

/** Remove legacy question-mark prefixes and normalize display labels. */
const cleanPortLabel = (value: unknown): string | null => {
  if (value === null || value === undefined) return null
  const text = String(value).trim().replace(/^\?\s*/, '')
  return text || null
}

const normalizePortState = (value: unknown): WireState => {
  const text = String(value ?? '').trim().toLowerCase()
  if (text === 'up' || text === 'active' || text === 'connected' || text.includes(' up')) return 'up'
  if (text === 'down' || text === 'inactive' || text === 'disconnected' || text.includes('down')) return 'down'
  return 'unknown'
}

function side(device: Item, peerName: string): Connection {
  const interfaces = Array.isArray(device.interfaces) ? device.interfaces : []
  for (const item of interfaces) {
    if (!item || typeof item !== 'object') continue
    const peer = (item.peers || []).find((p: Item) => alias(p.device) === alias(peerName))
    const remote = peer ? { peer: peer.device, port: peer.interface } : parsePeer(item.connected_to)
    if (alias(remote.peer) !== alias(peerName)) continue
    const candidates = [item.status, item.link_status, item.protocol_status]
      .map(normalizePortState)
    // Prefer a reliable UP/DOWN value over a literal UNKNOWN value.
    const state = candidates.find((value) => value !== 'unknown') || 'unknown'
    const port = cleanPortLabel(item.name || item.interface || item.port)
    return { local: port, remote: cleanPortLabel(remote.port), state,
      source: String(item.connected_to || '') }
  }
  return null
}

const observedState = (a: Connection, b: Connection): WireState => {
  if (a?.state === 'down' || b?.state === 'down') return 'down'
  if (a?.state === 'up' || b?.state === 'up') return 'up'
  return 'unknown'
}

const placementOffsets: [number, number][] = [[0, -145], [0, 145], [-180, 0], [180, 0], [-150, -120], [150, -120], [-150, 120], [150, 120]]

/**
 * Keep the designed positions for the known topology, but place new EVE
 * devices beside an already positioned peer instead of dropping them into a
 * generic bottom row.  The edges still come from the observed JSON; this only
 * chooses presentation coordinates.
 */
export function positionDevices(devices: Item[], edges: string[][] = []): DevicePoint[] {
  const points = new Map<string, DevicePoint>()
  const occupied = (x: number, y: number) => [...points.values()].some((p) => Math.hypot(p.x - x, p.y - y) < 115)
  devices.forEach((device) => {
    const fixed = PREFERRED_POSITIONS[String(device.name)] || preferredPositionsByAlias.get(alias(String(device.name)))
    if (fixed) points.set(String(device.name), { device, x: fixed[0], y: fixed[1] })
  })

  const unresolved = devices.filter((device) => !points.has(String(device.name)))
  let fallback = 0
  unresolved.forEach((device) => {
    const name = String(device.name)
    const peerNames = edges
      .filter(([a, b]) => a === name || b === name)
      .flatMap(([a, b]) => [a === name ? b : a])
    const anchor = peerNames.map((peer) => points.get(peer)).find(Boolean)
    let chosen: [number, number] | undefined
    if (anchor) {
      chosen = placementOffsets
        .map(([dx, dy]) => [anchor.x + dx, anchor.y + dy] as [number, number])
        .find(([x, y]) => x > 70 && x < W - 70 && y > 55 && y < H - 55 && !occupied(x, y))
    }
    if (!chosen) {
      while (occupied(805 + (fallback % 4) * 205, 850 + Math.floor(fallback / 4) * 120)) fallback += 1
      chosen = [805 + (fallback % 4) * 205, 850 + Math.floor(fallback / 4) * 120]
      fallback += 1
    }
    points.set(name, { device, x: chosen[0], y: chosen[1] })
  })
  return devices.map((device) => points.get(String(device.name))!)
}

export function positionEdges(devices: Item[], edges: string[][]): EdgeView[] {
  const points = positionDevices(devices, edges)
  const byName = new Map(points.map((item) => [String(item.device.name), item]))
  return edges.flatMap(([from, to]) => {
    const a = byName.get(from), b = byName.get(to)
    if (!a || !b) return []
    const sa = side(a.device, to)
    const sb = side(b.device, from)
    return [{ from, to, a, b,
      portA: sa?.local || sb?.remote || null,
      portB: sb?.local || sa?.remote || null,
      originA: sa?.local ? 'local' : sb?.remote ? 'peer' : 'missing',
      originB: sb?.local ? 'local' : sa?.remote ? 'peer' : 'missing',
      state: observedState(sa, sb),
      portStateA: sa?.state || 'unknown',
      portStateB: sb?.state || 'unknown' }]
  })
}

const statusOf = (item: Item): 'up' | 'down' | 'unknown' => {
  const status = String(item.status || '').toLowerCase()
  return status === 'up' ? 'up' : status === 'down' ? 'down' : 'unknown'
}
const getIp = (item: Item) => String(item.ip || (item.interfaces || []).map((i: Item) => i.ip_address).find(Boolean) || 'Chưa quan sát')

function DeviceIcon({ type, name }: { type: string; name: string }) {
  const t = type.toLowerCase()
  const isServer = name.toLowerCase() === 'server_farm' || t === 'server'
  if (isServer) return <g className="et-glyph et-glyph-server">
    <rect x="-25" y="-30" width="50" height="61" rx="7" />
    {[-17, -3, 11].map((y) => <g key={y}><rect x="-17" y={y} width="34" height="10" rx="2" className="et-cutout" /><circle cx="10" cy={y + 5} r="2" className="et-led" /></g>)}
  </g>
  if (t.includes('firewall')) return <g className="et-glyph et-glyph-firewall">
    <path d="M-29 -28 H29 V29 H-29 Z" />
    {[-15, -1, 13].map((y) => <path key={y} className="et-brick" d={`M-28 ${y} H28`} />)}
    <path className="et-brick" d="M0 -28 V-15 M-14 -15 V-1 M14 -15 V-1 M0 -1 V13 M-14 13 V29 M14 13 V29" />
  </g>
  if (t.includes('l3') || t.includes('core')) return <g className="et-glyph et-glyph-core">
    <rect x="-29" y="-29" width="58" height="58" rx="9" />
    <circle className="et-cutout" cx="0" cy="0" r="7" />
    <path className="et-iconline" d="M0 -20 V-8 M0 8 V20 M-20 0 H-8 M8 0 H20 M-15 -15 L-7 -7 M7 7 L15 15 M15 -15 L7 -7 M-7 7 L-15 15" />
  </g>
  if (t.includes('switch')) return <g className="et-glyph et-glyph-switch">
    <rect x="-34" y="-19" width="68" height="37" rx="6" />
    <path className="et-iconline" d="M-18 -7 L-6 -7 M-6 -7 L-10 -11 M-6 -7 L-10 -3 M4 -7 L16 -7 M16 -7 L12 -11 M16 -7 L12 -3" />
    {[-21, -9, 3, 15].map((x) => <rect key={x} x={x} y="5" width="7" height="6" rx="1" className="et-cutout" />)}
  </g>
  if (t.includes('router')) return <g className="et-glyph et-glyph-router">
    <ellipse cx="0" cy="0" rx="32" ry="26" />
    <path className="et-iconline" d="M0 -17 V17 M-20 0 H20 M0 -17 L-5 -11 M0 -17 L5 -11 M0 17 L-5 11 M0 17 L5 11 M-20 0 L-14 -5 M-20 0 L-14 5 M20 0 L14 -5 M20 0 L14 5" />
  </g>
  return <g className="et-glyph et-glyph-host">
    <rect x="-27" y="-26" width="54" height="38" rx="5" />
    <rect x="-20" y="-19" width="40" height="24" rx="2" className="et-screen" />
    <path className="et-iconline" d="M0 13 V23 M-15 23 H15" />
  </g>
}

function DeviceBadge({ point, selected, neighbor, onSelect }: { point: DevicePoint; selected: boolean; neighbor: boolean; onSelect: (name: string) => void }) {
  const {device,x,y} = point
  const state = statusOf(device)
  const label = String(device.name).replaceAll('_', ' ')
  return <g className={`et-node et-state-${state} ${selected ? 'et-selected' : ''} ${neighbor ? 'et-neighbor' : ''}`} transform={`translate(${x} ${y})`}
    role="button" tabIndex={0} aria-label={`${device.name} - ${state.toUpperCase()}`}
    onClick={() => onSelect(String(device.name))}
    onKeyDown={(event) => { if (event.key === 'Enter' || event.key === ' ') onSelect(String(device.name)) }}>
    <title>{`${device.name} • ${device.status_reason || state.toUpperCase()} • ${getIp(device)}`}</title>
    <circle className="et-node-aura" r="44" />
    <DeviceIcon type={String(device.type || 'host')} name={String(device.name)} />
    <circle className="et-status-pin" cx="34" cy="-30" r="10" />
    <text className="et-node-name" y="58" textAnchor="middle">{label}</text>
    <text className={`et-node-status et-text-${state}`} y="76" textAnchor="middle">{device.power_status === 'down' ? 'DOWN · ĐÃ TẮT' : state === 'down' ? 'DOWN · MẤT KẾT NỐI' : state.toUpperCase()}</text>
    {device.new_device && <text className="et-new-label" x="-40" y="-43">NEW</text>}
  </g>
}

function PortTag({ x, y, label, origin, state }: { x: number; y: number; label: string | null; origin: string; state: WireState }) {
  const stateLabel = state === 'up' ? 'UP' : state === 'down' ? 'DOWN' : 'UNKNOWN'
  const text = label ? `${label} ${stateLabel}` : `PORT ${stateLabel}`
  const w = Math.max(80, text.length * 8 + 18)
  return <g className={`et-port-tag et-port-${state}`} transform={`translate(${x} ${y})`}>
    <title>{label ? `${label} · ${stateLabel}${origin === 'peer' ? ' (cổng do thiết bị đối diện ghi nhận)' : ''}` : `Chưa quan sát được cổng kết nối · ${stateLabel}`}</title>
    <rect x={-w / 2} y="-11" width={w} height="23" rx="7" />
    <text textAnchor="middle" dominantBaseline="middle" y="1">{text}{origin === 'peer' ? '*' : ''}</text>
  </g>
}

function Wire({ edge, selectedName, onPick }: { edge: EdgeView; selectedName: string; onPick: (name: string) => void }) {
  const { a, b } = edge
  const dx = b.x - a.x, dy = b.y - a.y
  const len = Math.hypot(dx,dy) || 1
  const x1 = a.x + dx * 40/len, y1 = a.y + dy * 40/len
  const x2 = b.x - dx * 40/len, y2 = b.y - dy * 40/len
  const selected = !!selectedName && (selectedName === edge.from || selectedName === edge.to)
  const inactive = !!selectedName && !selected
  // Port tags are attached to each real observed endpoint; no invented ports.
  const ax = a.x + dx * Math.min(62 / len, .33), ay = a.y + dy * Math.min(62 / len, .33)
  const bx = b.x - dx * Math.min(62 / len, .33), by = b.y - dy * Math.min(62 / len, .33)
  const vertical = Math.abs(dy) > Math.abs(dx) * 1.5
  const offsetA = vertical ? 45 : -20
  const offsetB = vertical ? -45 : -20
  return <g className={`et-wire et-wire-${edge.state} ${selected ? 'et-wire-selected' : ''} ${inactive ? 'et-wire-muted' : ''}`}>
    <title>{`${edge.from} (${edge.portA || 'chưa rõ'}) ↔ ${edge.to} (${edge.portB || 'chưa rõ'}) • ${edge.state.toUpperCase()}`}</title>
    <line className="et-wire-hit" x1={x1} y1={y1} x2={x2} y2={y2} onClick={() => onPick(edge.from)} />
    <line className="et-wire-line" x1={x1} y1={y1} x2={x2} y2={y2} pointerEvents="none" />
    <PortTag x={ax + (vertical ? offsetA : 0)} y={ay + (vertical ? 0 : offsetA)} label={edge.portA} origin={edge.originA} state={edge.portStateA} />
    <PortTag x={bx + (vertical ? offsetB : 0)} y={by + (vertical ? 0 : offsetB)} label={edge.portB} origin={edge.originB} state={edge.portStateB} />
  </g>
}

function Group({ x, y, w, h, title, sub }: { x:number; y:number; w:number; h:number; title:string; sub?:string }) {
  return <g className="et-zone">
    <rect x={x} y={y} width={w} height={h} rx="17" />
    <rect className="et-zone-bar" x={x + 1} y={y + 1} width={w - 2} height="34" rx="16" />
    <text className="et-zone-label" x={x + 20} y={y + 22}>{title}</text>
    {sub && <text className="et-zone-sub" x={x + w - 18} y={y + 22} textAnchor="end">{sub}</text>}
  </g>
}

export default function EnterpriseTopologyMap({ devices, edges, selectedName, onSelect }: {
  devices: Item[]; edges: string[][]; selectedName: string; onSelect: (name: string) => void
}) {
  const [zoom, setZoom] = useState(100)
  const [portsVisible, setPortsVisible] = useState(true)
  const points = useMemo(() => positionDevices(devices, edges), [devices, edges])
  const wires = useMemo(() => positionEdges(devices, edges), [devices, edges])
  const extras = points.filter((item) => !PREFERRED_POSITIONS[String(item.device.name)])
  const height = Math.max(H, ...extras.map((p) => p.y + 110))
  const neighbors = new Set(wires.filter((w) => w.from === selectedName || w.to === selectedName).flatMap((w) => [w.from, w.to]))
  // "Net" is outside the counted topology. Display uplink only when observed on FW_external.
  const fwExternal = devices.find((d) => String(d.name).toLowerCase() === 'fw_external')
  const wan = fwExternal ? side(fwExternal, 'Net') : null
  const wanState: WireState = wan?.state || 'unknown'
  const totalStates = { up: 0, down: 0, unknown: 0 }
  devices.forEach((d) => { totalStates[statusOf(d)] += 1 })

  return <div className="et-root">
    <div className={`et-scroller ${portsVisible ? '' : 'et-hide-ports'}`}>
      <svg className="et-diagram" style={{ width: `${zoom}%` }} viewBox={`0 0 ${W} ${height}`} role="img" aria-label="Sơ đồ topology: nhóm thiết bị theo mô hình doanh nghiệp, các kết nối và nhãn cổng lấy từ JSON">
        <g className="et-scene-zones">
          <Group x={12} y={280} w={550} h={152} title="SERVER FARM / HỘI SỞ" sub="Core + Server" />
          <Group x={895} y={128} w={756} h={177} title="BRANCH OFFICE 01" sub="BO1 → Sw1 → VPC1" />
          <Group x={895} y={338} w={756} h={177} title="BRANCH OFFICE 02" sub="BO2 → Sw2 → VPC2" />
          <Group x={895} y={548} w={756} h={177} title="BRANCH OFFICE 03" sub="BO3 → Sw3 → VPC3" />
          <Group x={12} y={824} w={645} h={180} title="VLAN NỘI BỘ" sub="IT / KT / GUEST" />
          <rect className="et-wan-marker" x="222" y="43" width="216" height="43" rx="21" />
          <text className="et-wan-text" x="330" y="71" textAnchor="middle">NET / INTERNET</text>
          <text className="et-wan-note" x="330" y="101" textAnchor="middle">{wan ? 'Uplink ngoài sơ đồ thiết bị' : 'Chưa quan sát WAN trong JSON'}</text>
          <text className="et-zone-label et-core-note" x="741" y="277" textAnchor="middle">BACKBONE</text>
        </g>
        <g className="et-scene-wires">
          {/* The uplink is observed as FW_external -> Net, but does not count toward edges.length. */}
          {wan && <g className={`et-wan-wire et-wan-${wanState}`}>
            <title>{`FW_external ${wan.local || 'cổng chưa rõ'} ↔ Net · ${wanState.toUpperCase()} (uplink ngoài sơ đồ nội bộ)`}</title>
            <line x1="330" y1="87" x2="330" y2="132" />
            {portsVisible && <PortTag x={391} y={124} label={wan.local} origin="local" state={wanState} />}
          </g>}
          {wires.map((edge,index) => <Wire edge={edge} key={`${edge.from}:${edge.to}:${index}`} selectedName={selectedName} onPick={onSelect}/>)}
        </g>
        <g className="et-scene-nodes">{points.map((p) => <DeviceBadge point={p} selected={selectedName === p.device.name} neighbor={neighbors.has(p.device.name)} onSelect={onSelect} key={String(p.device.name)} />)}</g>
      </svg>
    </div>
    <div className="et-bottom-bar" aria-label="Trạng thái và điều khiển sơ đồ">
      <div className="et-status-summary" aria-label="Số thiết bị theo trạng thái">
        <span className="et-status-key et-key-up" title="Thiết bị UP">● UP <b>{totalStates.up}</b></span>
        <span className="et-status-key et-key-down" title="Thiết bị DOWN">● DOWN <b>{totalStates.down}</b></span>
        <span className="et-status-key et-key-unknown" title="Chưa xác định">● UNKNOWN <b>{totalStates.unknown}</b></span>
      </div>
      <div className="et-compact-controls" aria-label="Điều khiển phóng to thu nhỏ">
        <button type="button" className="et-mini-toggle" onClick={() => setPortsVisible((v) => !v)} title="Ẩn hoặc hiện tên cổng hai đầu dây">{portsVisible ? 'Ẩn cổng' : 'Hiện cổng'}</button>
        <button type="button" className="et-mini-button" onClick={() => setZoom((v) => Math.max(65, v - 15))} aria-label="Thu nhỏ" title="Thu nhỏ">−</button>
        <span className="et-mini-zoom" aria-live="polite">{zoom}%</span>
        <button type="button" className="et-mini-button" onClick={() => setZoom((v) => Math.min(200, v + 15))} aria-label="Phóng to" title="Phóng to">+</button>
        <button type="button" className="et-mini-fit" onClick={() => setZoom(100)} title="Vừa khung">Vừa</button>
      </div>
    </div>
    <div className="et-foot"><span><b>{devices.length}</b> thiết bị • <b>{edges.length}</b> kết nối nội bộ từ JSON</span><span><b>*</b> Cổng từ peer • <b>N/A</b> chưa quan sát • WAN ngoài kết nối nội bộ</span></div>
  </div>
}
