import { useEffect, useRef, useState } from 'react'

export type ChatMessage = { role: 'user' | 'assistant'; text: string; error?: boolean; rag_hits?: { rule_id: string; title: string }[] }
const STORAGE_KEY = 'toponetai-chat-gpt62-v1'

export function useChatSession() {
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
    const history = messages.filter((m) => !m.error)
    setMessages((items) => [...items, { role: 'user', text: value }])
    setPrompt('')
    setBusy(true)
    try {
      const response = await fetch('/api/chat', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prompt: value, history }),
      })
      const data = await response.json()
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`)
      setMessages((items) => [...items, {
        role: 'assistant', text: data.answer || data.error || 'No answer was returned.',
        error: data.mode === 'llm_error' || data.mode === 'missing_live_data' || !!data.error,
        rag_hits: Array.isArray(data.rag_hits) ? data.rag_hits
          .filter((hit: unknown): hit is { rule_id: string; title: string } =>
            !!hit && typeof hit === 'object' && typeof (hit as { rule_id?: unknown }).rule_id === 'string'
            && typeof (hit as { title?: unknown }).title === 'string')
          .map((hit: { rule_id: string; title: string }) => ({ rule_id: hit.rule_id, title: hit.title })) : [],
      }])
    } catch (error) {
      setMessages((items) => [...items, {
        role: 'assistant', error: true,
        text: `Could not send your question: ${error instanceof Error ? error.message : 'Connection error'}. Check that the dashboard server is running.`,
      }])
    } finally {
      inFlight.current = false
      setBusy(false)
    }
  }
  return { messages, prompt, setPrompt, busy, storageError, ask }
}
