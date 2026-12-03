import { useEffect, useRef, useState } from 'react'

export type ChatProvider = 'openai' | 'qwen'
export const MODEL_LABELS = { openai: 'OpenAI GPT-6.2 Sol', qwen: 'Qwen2.5-7B-Instruct · TopoNetAI' }
export type ChatMessage = { role: 'user' | 'assistant'; text: string; error?: boolean; provider?: ChatProvider; model?: string; rag_hits?: { rule_id: string; title: string }[] }
const STORAGE_KEY = 'toponetai-chat-gpt62-v1'
const PROVIDER_KEY = 'toponetai-chat-provider-v1'

export function useChatSession() {
  const [provider, setProvider] = useState<ChatProvider>(() => {
    try { return localStorage.getItem(PROVIDER_KEY) === 'qwen' ? 'qwen' : 'openai' } catch { return 'openai' }
  })
  const [messages, setMessages] = useState<ChatMessage[]>(() => {
    try {
      const saved: unknown = JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]')
      return Array.isArray(saved) ? saved.filter((m): m is ChatMessage =>
        m && (m.role === 'user' || m.role === 'assistant') && typeof m.text === 'string') : []
    } catch { return [] }
  })
  const [prompt, setPrompt] = useState('')
  const [busy, setBusy] = useState(false)
  const [storageError, setStorageError] = useState('')
  const inFlight = useRef(false)
  useEffect(() => { try { localStorage.setItem(PROVIDER_KEY, provider) } catch { /* Selection remains available in memory. */ } }, [provider])
  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(messages))
      setStorageError('')
    } catch {
      setStorageError('This browser could not save conversation history. It stays available across dashboard tabs until the page is reloaded.')
    }
  }, [messages])

  const ask = async (value = prompt) => {
    if (!value.trim() || inFlight.current) return
    inFlight.current = true
    const selected = provider
    const history = messages.filter((m) => !m.error && (m.provider || 'openai') === selected)
    setMessages((items) => [...items, { role: 'user', text: value, provider: selected }])
    setPrompt('')
    setBusy(true)
    try {
      const response = await fetch('/api/chat', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prompt: value, history, provider: selected }),
      })
      const data = await response.json()
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`)
      setMessages((items) => [...items, {
        role: 'assistant', text: data.answer || data.error || 'No answer was returned.',
        provider: selected, model: typeof data.llm?.model === 'string' ? data.llm.model : undefined,
        error: data.mode === 'llm_error' || data.mode === 'missing_live_data' || !!data.error,
        rag_hits: Array.isArray(data.rag_hits) ? data.rag_hits
          .filter((hit: unknown): hit is { rule_id: string; title: string } =>
            !!hit && typeof hit === 'object' && typeof (hit as { rule_id?: unknown }).rule_id === 'string'
            && typeof (hit as { title?: unknown }).title === 'string')
          .map((hit: { rule_id: string; title: string }) => ({ rule_id: hit.rule_id, title: hit.title })) : [],
      }])
    } catch (error) {
      setMessages((items) => [...items, {
        role: 'assistant', error: true, provider: selected,
        text: `Could not send your question: ${error instanceof Error ? error.message : 'Connection error'}. Check that the dashboard server is running.`,
      }])
    } finally {
      inFlight.current = false
      setBusy(false)
    }
  }
  const selectProvider = (next: ChatProvider) => { if (!inFlight.current && (next === 'openai' || next === 'qwen')) setProvider(next) }
  return { messages, prompt, setPrompt, busy, storageError, ask, provider, selectProvider }
}
