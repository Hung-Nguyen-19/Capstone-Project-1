import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'
import { test } from 'node:test'
import ts from 'typescript'

const require = createRequire(import.meta.url)
const source = readFileSync(new URL('../src/EnterpriseTopologyMap.tsx', import.meta.url), 'utf8')
  .replace(/^import ['"]\.\/enterprise-topology\.css['"]\r?\n/m, '')
const output = ts.transpileModule(source, { compilerOptions: {
  module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.React,
} }).outputText.replace(/from ['"]react['"]/g, `from ${JSON.stringify(pathToFileURL(require.resolve('react')).href)}`)
const { positionDevices, positionEdges, PREFERRED_POSITIONS } = await import(`data:text/javascript;base64,${Buffer.from(output).toString('base64')}`)

test('guest aliases stay in the VLAN slot to the right of KT without moving other nodes', () => {
  for (const guest of ['GUEST', 'GUESS', 'VPC_GUEST', 'VPC_GUESS']) {
    const devices = Object.keys(PREFERRED_POSITIONS).map((name) => ({ name: name === 'VPC_GUESS' ? guest : name }))
    const edges = [['HS', guest]]
    const before = JSON.stringify({ devices, edges })
    const points = positionDevices(devices, edges)
    for (const p of points) {
      const expected = PREFERRED_POSITIONS[p.device.name === guest ? 'VPC_GUESS' : p.device.name]
      assert.deepEqual([p.x, p.y], expected, p.device.name)
    }
    const wire = positionEdges(devices, edges)[0]
    assert.equal(wire.from, 'HS')
    assert.equal(wire.to, guest)
    assert.deepEqual([wire.b.x, wire.b.y], PREFERRED_POSITIONS.VPC_GUESS)
    assert.equal(JSON.stringify({ devices, edges }), before)
  }
})

test('a genuinely new device keeps its placement near its observed peer', () => {
  const devices = [{ name: 'HS' }, { name: 'VPC_KT' }, { name: 'GUEST' }, { name: 'GUEST2' }]
  const points = positionDevices(devices, [['HS', 'GUEST'], ['HS', 'GUEST2']])
  const extra = points.find((p) => p.device.name === 'GUEST2')
  assert.deepEqual([extra.x, extra.y], [330, 553])
  assert.notDeepEqual([extra.x, extra.y], PREFERRED_POSITIONS.VPC_GUESS)
})
