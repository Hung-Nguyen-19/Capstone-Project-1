/**
 * Deterministic tree layout for observed connected_to edges.
 * A spanning forest is used ONLY to assign positions; all real edges are retained.
 * Disconnected devices stay visible without invented links.
 */
export type TopologyDevice = { name?: string; type?: string; status?: string }
export type TopologyPoint = { x: number; y: number; depth: number; parent: string | null }
export type TopologyLayout = {
  points: Map<string, TopologyPoint>
  width: number
  height: number
  depths: number[]
  treeEdges: Set<string>
}

const NODE_GAP = 170
const MARGIN_X = 96
const START_Y = 105
const DEPTH_GAP = 122

export const edgeKey = (a: string, b: string) => [a, b].sort().join('\u0000')

function rank(name: string, parent: string): number {
  if (parent === 'Core_Switch') {
    const order = ['FW_external', 'FW_internal', 'Server_Farm', 'Router_Center']
    const index = order.indexOf(name)
    return index < 0 ? 20 : index
  }
  if (parent === 'HS') {
    const index = ['VPC_IT', 'VPC_KT', 'VPC_GUESS'].indexOf(name)
    return index < 0 ? 20 : index
  }
  const branch = /^(?:BO|Sw|VPC)(\d+)$/i.exec(name)
  return branch ? Number(branch[1]) : 20
}

export function layoutTopology(devices: TopologyDevice[], edges: string[][]): TopologyLayout {
  const names = [...new Set(devices.map((item) => String(item.name || '')).filter(Boolean))]
  const available = new Set(names)
  const graph = new Map<string, Set<string>>(names.map((name) => [name, new Set<string>()]))
  for (const [a, b] of edges) {
    if (!a || !b || a === b || !available.has(a) || !available.has(b)) continue
    graph.get(a)!.add(b)
    graph.get(b)!.add(a)
  }
  const sortChildren = (parent: string, list: string[]) => list.sort((a, b) =>
    rank(a, parent) - rank(b, parent) || a.localeCompare(b, 'en', { numeric: true }))
  const roots: string[] = []
  const preferred = names.includes('Core_Switch') ? 'Core_Switch'
    : [...names].sort((a, b) => (graph.get(b)?.size || 0) - (graph.get(a)?.size || 0) || a.localeCompare(b))[0]
  if (preferred) roots.push(preferred)
  const parent = new Map<string, string | null>()
  const children = new Map<string, string[]>(names.map((name) => [name, []]))
  const treeEdges = new Set<string>()
  const queue: string[] = []
  const explore = (root: string) => {
    parent.set(root, null)
    queue.push(root)
    while (queue.length) {
      const current = queue.shift()!
      for (const next of sortChildren(current, [...(graph.get(current) || [])])) {
        if (parent.has(next)) continue
        parent.set(next, current)
        children.get(current)!.push(next)
        treeEdges.add(edgeKey(current, next))
        queue.push(next)
      }
    }
  }
  if (preferred) explore(preferred)
  // A second component is displayed alongside the main tree, without phantom links.
  for (const name of names) {
    if (!parent.has(name)) { roots.push(name); explore(name) }
  }
  const depthByName = new Map<string, number>()
  const weightByName = new Map<string, number>()
  function measure(name: string, depth: number): number {
    depthByName.set(name, depth)
    const weight = (children.get(name) || []).reduce((sum, child) => sum + measure(child, depth + 1), 0) || 1
    weightByName.set(name, weight)
    return weight
  }
  for (const root of roots) measure(root, 0)
  const points = new Map<string, TopologyPoint>()
  let leafOffset = 0
  function position(name: string, startLeaf: number): void {
    const kids = children.get(name) || []
    let x: number
    if (!kids.length) x = MARGIN_X + NODE_GAP * startLeaf
    else {
      let index = startLeaf
      for (const child of kids) {
        position(child, index)
        index += weightByName.get(child) || 1
      }
      const a = points.get(kids[0])!
      const b = points.get(kids[kids.length - 1])!
      x = (a.x + b.x) / 2
    }
    points.set(name, { x, y: START_Y + (depthByName.get(name) || 0) * DEPTH_GAP,
      depth: depthByName.get(name) || 0, parent: parent.get(name) || null })
  }
  for (const root of roots) {
    position(root, leafOffset)
    leafOffset += (weightByName.get(root) || 1) + 0.3
  }
  const maxDepth = Math.max(0, ...depthByName.values())
  return {
    points,
    width: Math.max(850, Math.ceil(MARGIN_X * 2 + (Math.max(leafOffset - 0.3, 1) - 1) * NODE_GAP)),
    height: START_Y + maxDepth * DEPTH_GAP + 83,
    depths: Array.from({ length: maxDepth + 1 }, (_, i) => i),
    treeEdges,
  }
}

export function topologyRole(type: string, name: string = ''): string {
  if (name.toLowerCase().includes('server')) return 'SV'
  const t = String(type || '').toLowerCase()
  if (t.includes('firewall') || t.includes('pfsense')) return 'FW'
  if (t.includes('router')) return 'RT'
  if (t.includes('switch')) return 'SW'
  if (t === 'host') return 'PC'
  return 'ND'
}
