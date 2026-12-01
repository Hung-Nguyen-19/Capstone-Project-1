import { useMemo } from 'react'
import { Cloud, HardDrive, Laptop, Network, Router, Server, ShieldCheck, Unplug, Wifi } from 'lucide-react'
import { buildEnterpriseLayout, enterpriseEdgePath } from './enterpriseLayout'

type Device = Record<string, any>
type Props = {
  devices: Device[]
  edges: string[][]
  selectedName: string
  onSelect: (name: string) => void
  zoom?: number
  compact?: boolean
}

function statusOf(device: Device) {
  const raw = String(device.status || '').toLowerCase()
  return raw === 'up' ? 'UP' : raw === 'down' ? 'DOWN' : 'UNKNOWN'
}

function deviceRole(device: Device) {
  const name = String(device.name || '').toLowerCase()
  const kind = String(device.type || '').toLowerCase()
  if (name.includes('server')) return 'server'
  if (kind.includes('firewall') || kind.includes('pfsense')) return 'firewall'
  if (kind.includes('router')) return 'router'
  if (kind.includes('switch')) return 'switch'
  if (kind.includes('host')) return 'host'
  return 'other'
}

const groupLabel: Record<string, string> = {
  FW_external: 'Tường lửa WAN', FW_internal: 'Tường lửa nội bộ', Router_Center: 'Kết nối chi nhánh',
  Core_Switch: 'Core / trung tâm', Server_Farm: 'Máy chủ', HS: 'Switch hội sở',
  VPC_IT: 'VLAN IT', VPC_KT: 'VLAN KT', VPC_GUESS: 'VLAN GUEST',
  BO1: 'Router BO1', BO2: 'Router BO2', BO3: 'Router BO3',
  Sw1: 'Switch BO1', Sw2: 'Switch BO2', Sw3: 'Switch BO3',
  VPC1: 'PC BO1', VPC2: 'PC BO2', VPC3: 'PC BO3',
}

function IconFor({ role, x, y }: { role: string; x: number; y: number }) {
  const p = { x: x - 19, y: y - 27, width: 38, height: 38, strokeWidth: 1.75 }
  switch (role) {
    case 'server': return <Server {...p} />
    case 'firewall': return <ShieldCheck {...p} />
    case 'router': return <Router {...p} />
    case 'switch': return <Network {...p} />
    case 'host': return <Laptop {...p} />
    default: return <HardDrive {...p} />
  }
}

/** Interactive SVG: group boxes imitate a classic network diagram, edges are real observations. */
export default function EnterpriseTopology({ devices, edges, selectedName, onSelect, zoom = 100, compact = false }: Props) {
  const layout = useMemo(() => buildEnterpriseLayout(devices, edges), [devices, edges])
  const deviceByName = useMemo(() => new Map(devices.map((d) => [String(d.name), d])), [devices])
  const neighbors = new Set<string>([selectedName])
  for (const [a, b] of layout.edges) {
    if (a === selectedName) neighbors.add(b)
    if (b === selectedName) neighbors.add(a)
  }
  const groupState = (members: string[]) => {
    const existing = members.map((name) => deviceByName.get(name)).filter((d): d is Device => Boolean(d))
    const down = existing.filter((d) => statusOf(d) === 'DOWN').length
    const unknown = existing.filter((d) => statusOf(d) === 'UNKNOWN').length
    return { total: existing.length, down, unknown }
  }

  return <div className="enterprise-scroll" aria-label="Sơ đồ doanh nghiệp theo khu vực và kết nối thực tế">
    <svg className={`enterprise-svg${compact ? ' is-compact' : ''}`} viewBox={`0 0 ${layout.width} ${layout.height}`}
      style={{ width: `${zoom}%` }} xmlns="http://www.w3.org/2000/svg"
      role="img" aria-label={`${devices.length} thiết bị, ${layout.edges.length} liên kết quan sát trong NetTopoAI`}>
      <defs>
        <pattern id="enterprise-grid" width="22" height="22" patternUnits="userSpaceOnUse">
          <path d="M 22 0 L 0 0 0 22" fill="none" className="enterprise-grid-line" strokeWidth=".45" />
        </pattern>
        <linearGradient id="enterprise-node-bg" x1="0" x2="1" y1="0" y2="1">
          <stop offset="0" stopColor="var(--surface-raised)" /><stop offset="1" stopColor="var(--surface-soft)" />
        </linearGradient>
      </defs>
      <rect width={layout.width} height={layout.height} rx="14" className="enterprise-surface" />
      <rect width={layout.width} height={layout.height} fill="url(#enterprise-grid)" opacity=".4" />
      {/* Logical WAN reference, not one of the observed nodes or links. */}
      {deviceByName.has('FW_external') && <g className="enterprise-internet">
        <rect x="176" y="35" width="292" height="103" rx="15" className="enterprise-wan-panel" />
        <Cloud x={198} y={53} width={45} height={40} strokeWidth={1.6}/>
        <text x="255" y="68" className="enterprise-wan-title">INTERNET / WAN</text>
        <text x="255" y="87" className="enterprise-wan-caption">Minh họa khu vực WAN</text>
        <text x="197" y="118" className="enterprise-wan-disclaimer">Chưa xác nhận liên kết WAN trong JSON</text>
        <Unplug x={475} y={89} width={18} height={18} className="enterprise-wan-disconnected" />
      </g>}
      {layout.zones.map((zone) => {
        const state = groupState(zone.members)
        return <g className={`enterprise-zone enterprise-zone-${zone.kind}`} key={zone.id}>
          <rect x={zone.x} y={zone.y} width={zone.width} height={zone.height} rx="17" className="enterprise-zone-frame" />
          <path d={`M ${zone.x + 16} ${zone.y + 47} H ${zone.x + zone.width - 16}`} className="enterprise-zone-divider" />
          <text x={zone.x + 23} y={zone.y + 31} className="enterprise-zone-title">{zone.title}</text>
          <text x={zone.x + zone.width - 24} y={zone.y + 31} className="enterprise-zone-count" textAnchor="end">
            {state.total} NODE{state.total === 1 ? '' : 'S'}{state.down ? `  ·  ${state.down} DOWN` : ''}{state.unknown ? `  ·  ${state.unknown} UNKNOWN` : ''}
          </text>
          <text x={zone.x + 24} y={zone.y + zone.height - 15} className="enterprise-zone-caption">{zone.caption}</text>
        </g>
      })}
      {deviceByName.has('Router_Center') && <g className="enterprise-core-label">
        <rect x="606" y="347" width="174" height="34" rx="9" className="enterprise-core-tag" />
        <Wifi x={621} y={357} width={14} height={14}/>
        <text x="645" y="368">WAN / ROUTING HUB</text>
      </g>}
      {deviceByName.has('FW_internal') && <text x="400" y="641" className="enterprise-outside-label">POLICY / ZONE FIREWALL</text>}
      {deviceByName.has('HS') && <text x="405" y="771" className="enterprise-outside-label">PHÂN PHỐI VLAN</text>}
      {layout.extras.length > 0 && <g>
        <rect x="45" y="1092" width="1538" height={layout.height - 1115} rx="15" className="enterprise-zone-frame" />
        <text x="72" y="1140" className="enterprise-zone-title">THIẾT BỊ MỚI / CHƯA PHÂN NHÓM</text>
      </g>}
      <g className="enterprise-links">
        {layout.edges.map(([a, b]) => {
          const d = enterpriseEdgePath(a, b, layout.points)
          if (!d) return null
          const highlighted = Boolean(selectedName && (a === selectedName || b === selectedName))
          const muted = Boolean(selectedName && !highlighted)
          const troubled = statusOf(deviceByName.get(a) || {}) === 'DOWN' || statusOf(deviceByName.get(b) || {}) === 'DOWN'
          return <path key={`${a}\0${b}`} d={d}
            className={`enterprise-edge${highlighted ? ' is-related' : ''}${muted ? ' is-muted' : ''}${troubled ? ' is-troubled' : ''}`}
            aria-label={`Liên kết ${a} đến ${b}`}><title>{a} ↔ {b} (theo JSON)</title></path>
        })}
      </g>
      <g className="enterprise-devices">
        {devices.map((device) => {
          const name = String(device.name || '')
          const p = layout.points.get(name)
          if (!p) return null
          const role = deviceRole(device)
          const status = statusOf(device).toLowerCase()
          const related = !selectedName || neighbors.has(name)
          const selected = selectedName === name
          const ip = role === 'host' ? String(device.ip || 'Chưa ghi nhận IP') :
            ((device.interfaces || []).map((item: Device) => item.ip_address).filter(Boolean).slice(0, 2).join(', ') || 'Chưa ghi nhận IP')
          return <g key={name}
            className={`enterprise-device enterprise-role-${role} enterprise-status-${status}${selected ? ' is-selected' : ''}${related ? '' : ' is-muted'}`}
            role="button" tabIndex={0} aria-label={`${name}, ${status}, chọn để xem liên kết`}
            onClick={() => onSelect(selected ? '' : name)}
            onKeyDown={(event) => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); onSelect(selected ? '' : name) } }}>
            <title>{name} · {status.toUpperCase()} · {ip}</title>
            <rect x={p.x - 46} y={p.y - 43} width="92" height="86" rx="16" className="enterprise-device-card" />
            <rect x={p.x - 35} y={p.y - 34} width="70" height="61" rx="12" className="enterprise-device-icon-bg" />
            <g className="enterprise-device-icon"><IconFor role={role} x={p.x} y={p.y} /></g>
            <circle className="enterprise-device-status-dot" cx={p.x + 39} cy={p.y - 36} r="8" />
            <circle className="enterprise-device-status-inner" cx={p.x + 39} cy={p.y - 36} r="3" />
            <text x={p.x} y={p.y + 60} textAnchor="middle" className="enterprise-device-name">{name}</text>
            {!compact && <text x={p.x} y={p.y + 76} textAnchor="middle" className="enterprise-device-desc">{groupLabel[name] || String(device.type || 'Thiết bị')}</text>}
          </g>
        })}
      </g>
      <g className="enterprise-footnote">
        <text x="46" y={layout.height - 18}>SƠ ĐỒ PHÂN NHÓM LOGIC  ·  ĐƯỜNG NỐI CHỈ HIỂN THỊ KHI CÓ TRONG SNAPSHOT. KHÔNG SUY DIỄN ĐƯỜNG RA INTERNET.</text>
        <text x={layout.width - 46} y={layout.height - 18} textAnchor="end">NETTOPOAI / READ ONLY</text>
      </g>
    </svg>
  </div>
}
