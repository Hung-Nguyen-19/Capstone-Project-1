import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'
import { test } from 'node:test'
import React from 'react'
import TestRenderer, { act } from 'react-test-renderer'
import ts from 'typescript'

const require = createRequire(import.meta.url)
const source = readFileSync(new URL('../src/useChatSession.ts', import.meta.url), 'utf8')
const output = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } }).outputText
  .replace(/from ['"]react['"]/g, `from ${JSON.stringify(pathToFileURL(require.resolve('react')).href)}`)
const { useChatSession } = await import(`data:text/javascript;base64,${Buffer.from(output).toString('base64')}`)

test('keeps all turns across navigation, pending responses and reload', async () => {
  const storage = new Map()
  globalThis.localStorage = { getItem: (k) => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v) }
  let current
  function Assistant({ chat }) { return React.createElement('div', {}, chat.messages.map((m) => m.text).join('|')) }
  function App({ page }) {
    current = useChatSession()
    return page === 'assistant' ? React.createElement(Assistant, { chat: current }) : React.createElement('div', {}, page)
  }
  let renderer
  act(() => { renderer = TestRenderer.create(React.createElement(App, { page: 'assistant' })) })
  let finish
  let request
  globalThis.fetch = (_, options) => {
    request = JSON.parse(options.body)
    return new Promise((resolve) => { finish = (answer) => resolve({ ok: true, json: async () => ({ answer, mode: 'live:openai:gpt-6.2-sol' }) }) })
  }
  let pending
  act(() => { pending = current.ask('R1?') })
  assert.deepEqual(request.history, [])
  act(() => { renderer.update(React.createElement(App, { page: 'topology' })) })
  assert.equal(current.busy, true)
  await act(async () => { finish('R1 is down'); await pending })
  act(() => { renderer.update(React.createElement(App, { page: 'assistant' })) })
  assert.equal(current.messages.length, 2)
  assert.match(renderer.toJSON().children[0], /R1 is down/)
  act(() => { pending = current.ask('Vì sao?') })
  assert.equal(request.history.length, 2)
  assert.equal(request.history[1].text, 'R1 is down')
  await act(async () => { finish('Cần thêm bằng chứng'); await pending })
  act(() => { renderer.update(React.createElement(App, { page: 'alerts' })) })
  act(() => { renderer.unmount() })
  act(() => { renderer = TestRenderer.create(React.createElement(App, { page: 'assistant' })) })
  assert.equal(current.messages.length, 4)
  assert.equal(current.messages[3].text, 'Cần thêm bằng chứng')
  act(() => { renderer.unmount() })
})

test('API errors remain visible and storage failure does not discard in-memory history', async () => {
  globalThis.localStorage = { getItem: () => null, setItem: () => { throw new Error('quota') } }
  globalThis.fetch = async () => ({ ok: true, json: async () => ({ answer: 'HTTP 429', mode: 'llm_error' }) })
  let chat, renderer
  function Harness() { chat = useChatSession(); return null }
  act(() => { renderer = TestRenderer.create(React.createElement(Harness)) })
  await act(async () => { await chat.ask('status?') })
  assert.equal(chat.messages.length, 2)
  assert.equal(chat.messages[1].error, true)
  assert.match(chat.storageError, /browser could not save/)
  act(() => { renderer.unmount() })
})
