/**
 * Sơ đồ doanh nghiệp đọc từ dữ liệu quan sát.
 * Tọa độ chỉ biểu diễn nhóm/khu vực, tuyệt đối KHÔNG tạo cạnh mạng mới.
 * Mọi cạnh SVG chỉ được sinh từ snapshot.edges.
 */
export type EnterpriseDevice = { name?: string; type?: string; status?: string }
export type EnterprisePoint = { x: number; y: number; zone: string }
export type EnterpriseZone = { id: string; title: string; caption: string; x: number; y: number; width: number; height: number; members: string[]; kind: 'hq' | 'branch' | 'vlan' }
export type EnterpriseLayout = {
  points: Map<string, EnterprisePoint>
  zones: EnterpriseZone[]
  width: number
  height: number
  // Only the observed pairs; the visual diagram must never add synthetic links.
  edges: string[][]
  extras: string[]
}

export const ENTERPRISE_POSITIONS: Record<string, EnterprisePoint> = {
  FW_external: { x: 322, y: 209, zone: 'wan' },
  Server_Farm: { x: 114, y: 445, zone: 'hq' },
  Core_Switch: { x: 322, y: 445, zone: 'hq' },
  Router_Center: { x: 693, y: 445, zone: 'hub' },
  FW_internal: { x: 322, y: 656, zone: 'internal' },
  HS: { x: 322, y: 786, zone: 'internal' },
  VPC_IT: { x: 130, y: 974, zone: 'vlan' },
  VPC_KT: { x: 322, y: 974, zone: 'vlan' },
  VPC_GUESS: { x: 516, y: 974, zone: 'vlan' },
  BO1: { x: 942, y: 222, zone: 'branch1' },
  Sw1: { x: 1184, y: 222, zone: 'branch1' },
  VPC1: { x: 1460, y: 222, zone: 'branch1' },
  BO2: { x: 942, y: 479, zone: 'branch2' },
  Sw2: { x: 1184, y: 479, zone: 'branch2' },
  VPC2: { x: 1460, y: 479, zone: 'branch2' },
  BO3: { x: 942, y: 735, zone: 'branch3' },
  Sw3: { x: 1184, y: 735, zone: 'branch3' },
  VPC3: { x: 1460, y: 735, zone: 'branch3' },
}

const ZONES: EnterpriseZone[] = [
  { id: 'hq', title: 'HỘI SỞ / SERVER FARM', caption: 'Mạng trung tâm · máy chủ & core', x: 35, y: 332, width: 522, height: 223, members: ['Server_Farm', 'Core_Switch'], kind: 'hq' },
  { id: 'branch1', title: 'BRANCH OFFICE 01', caption: 'BO1 · Switch · PC', x: 831, y: 103, width: 763, height: 231, members: ['BO1', 'Sw1', 'VPC1'], kind: 'branch' },
  { id: 'branch2', title: 'BRANCH OFFICE 02', caption: 'BO2 · Switch · PC', x: 831, y: 360, width: 763, height: 231, members: ['BO2', 'Sw2', 'VPC2'], kind: 'branch' },
  { id: 'branch3', title: 'BRANCH OFFICE 03', caption: 'BO3 · Switch · PC', x: 831, y: 616, width: 763, height: 231, members: ['BO3', 'Sw3', 'VPC3'], kind: 'branch' },
  { id: 'vlan', title: 'PHÂN ĐOẠN MẠNG NỘI BỘ', caption: 'VLAN IT · KT · GUEST', x: 34, y: 857, width: 604, height: 204, members: ['VPC_IT', 'VPC_KT', 'VPC_GUESS'], kind: 'vlan' },
]

export const observedEdgeKey = (a: string, b: string) => [a, b].sort().join('\u0000')

export function buildEnterpriseLayout(devices: EnterpriseDevice[], edges: string[][]): EnterpriseLayout {
  const names = [...new Set(devices.map((device) => String(device.name || '')).filter(Boolean))]
  const available = new Set(names)
  const points = new Map<string, EnterprisePoint>()
  const extras: string[] = []
  for (const name of names) {
    if (ENTERPRISE_POSITIONS[name]) points.set(name, { ...ENTERPRISE_POSITIONS[name] })
    else extras.push(name)
  }
  // New names are placed in a separate discovery zone; never disappear.
  extras.sort((a, b) => a.localeCompare(b, 'en', { numeric: true }))
  const columns = 5
  for (let i = 0; i < extras.length; i++) {
    points.set(extras[i], { x: 150 + (i % columns) * 302, y: 1180 + Math.floor(i / columns) * 135, zone: 'extras' })
  }
  const seen = new Set<string>()
  const realEdges: string[][] = []
  for (const [a, b] of edges) {
    if (!a || !b || a === b || !available.has(a) || !available.has(b)) continue
    const key = observedEdgeKey(a, b)
    if (seen.has(key)) continue
    seen.add(key)
    realEdges.push([a, b])
  }
  const zones = ZONES.filter((zone) => zone.members.some((name) => available.has(name)))
  return { points, zones, edges: realEdges, extras, width: 1630, height: extras.length ? 1270 + Math.floor((extras.length - 1) / columns) * 135 : 1100 }
}

/** Rectilinear paths for this known topology, generic elbow for any new observed edge. */
export function enterpriseEdgePath(a: string, b: string, points: Map<string, EnterprisePoint>): string {
  const p = points.get(a), q = points.get(b)
  if (!p || !q) return ''
  const pair = observedEdgeKey(a, b)
  const is = (x: string, y: string) => pair === observedEdgeKey(x, y)
  const row = (left: string, right: string) => {
    const u = points.get(left)!, v = points.get(right)!
    return `M ${u.x + 49} ${u.y} H ${v.x - 49}`
  }
  const column = (upper: string, lower: string) => {
    const u = points.get(upper)!, v = points.get(lower)!
    return `M ${u.x} ${u.y + 44} V ${v.y - 44}`
  }
  if (is('Server_Farm', 'Core_Switch')) return row('Server_Farm', 'Core_Switch')
  if (is('Core_Switch', 'Router_Center')) return row('Core_Switch', 'Router_Center')
  if (is('Core_Switch', 'FW_external')) return column('FW_external', 'Core_Switch')
  if (is('Core_Switch', 'FW_internal')) return column('Core_Switch', 'FW_internal')
  if (is('FW_internal', 'HS')) return column('FW_internal', 'HS')
  for (const number of [1, 2, 3]) {
    if (is(`BO${number}`, `Sw${number}`)) return row(`BO${number}`, `Sw${number}`)
    if (is(`Sw${number}`, `VPC${number}`)) return row(`Sw${number}`, `VPC${number}`)
    if (is('Router_Center', `BO${number}`)) {
      const router = points.get('Router_Center')!, bo = points.get(`BO${number}`)!
      // Three distinct lanes outside branch boxes.
      const busX = 774 + number * 14
      return `M ${router.x + 48} ${router.y} H ${busX} V ${bo.y} H ${bo.x - 49}`
    }
  }
  for (const name of ['VPC_IT', 'VPC_KT', 'VPC_GUESS']) {
    if (is('HS', name)) {
      const hs = points.get('HS')!, host = points.get(name)!
      const midY = 848
      return `M ${hs.x} ${hs.y + 44} V ${midY} H ${host.x} V ${host.y - 44}`
    }
  }
  if (Math.abs(p.y - q.y) <= 5) {
    const left = p.x < q.x ? p : q, right = p.x < q.x ? q : p
    return `M ${left.x + 49} ${left.y} H ${right.x - 49}`
  }
  if (Math.abs(p.x - q.x) <= 5) {
    const up = p.y < q.y ? p : q, down = p.y < q.y ? q : p
    return `M ${up.x} ${up.y + 44} V ${down.y - 44}`
  }
  const midX = (p.x + q.x) / 2
  return `M ${p.x} ${p.y} H ${midX} V ${q.y} H ${q.x}`
}
