import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { ArrowUpRight, Clock3, ShieldAlert, X } from 'lucide-react'
import { AlertEntry, AlertRecord, createNotificationFeedTracker, formatVietnamTime, parseTimestamp } from './alertData'

type Toast = AlertEntry & { expiresAt: number }
const DURATION = 12_000

function AlertToast({ toast, onDismiss, onView }: { toast: Toast; onDismiss: (id: string) => void; onView: (entry: AlertEntry) => void }) {
  useEffect(() => {
    const timer = setTimeout(() => onDismiss(toast.id), Math.max(0, toast.expiresAt - Date.now()))
    return () => clearTimeout(timer)
  }, [toast.id, toast.expiresAt, onDismiss])
  const severity = String(toast.record.severity || 'info').toLowerCase()
  return <article className={`alert-toast toast-${severity}`}>
    <div className="toast-heading"><ShieldAlert size={17} /><span>{toast.notificationKind === 'reminder' ? 'Ongoing alert · reminder' : 'New alert'}</span><b>{severity}</b><button className="icon-button" aria-label="Dismiss notification" onClick={() => onDismiss(toast.id)}><X size={15} /></button></div>
    <strong className="toast-device">{toast.record.device || 'Network scope'}</strong>
    <p className="toast-message">{toast.record.message || toast.record.field || toast.record.event_type || 'New observation'}</p>
    <div className="toast-time"><Clock3 size={13} />{toast.notificationKind === 'reminder' && <span>Last confirmed</span>}<time dateTime={parseTimestamp(toast.timestamp)?.toISOString()}>{formatVietnamTime(toast.timestamp)}</time><span>UTC+7</span></div>
    <button className="text-button toast-view" onClick={() => { onView(toast); onDismiss(toast.id) }}>View details <ArrowUpRight size={14} /></button>
    <span className="toast-lifetime" aria-hidden="true" />
  </article>
}

export default function AlertNotifications({ snapshot, onView }: { snapshot: AlertRecord | null; onView: (entry: AlertEntry) => void }) {
  const tracker = useRef<ReturnType<typeof createNotificationFeedTracker>>()
  if (!tracker.current) tracker.current = createNotificationFeedTracker()
  const [toasts, setToasts] = useState<Toast[]>([])
  const dismiss = useCallback((id: string) => setToasts((items) => items.filter((item) => item.id !== id)), [])
  useEffect(() => {
    if (!snapshot) return
    const incoming = tracker.current!.update(snapshot)
    if (!incoming.length) return
    const now = Date.now()
    setToasts((items) => [...incoming.map((entry) => ({ ...entry, expiresAt: now + DURATION })), ...items.filter((item) => item.expiresAt > now)].slice(0, 3))
  }, [snapshot])
  return createPortal(<aside className="alert-notifications" aria-label="Live alert notifications" aria-live="polite" aria-relevant="additions" aria-atomic="false">
    {toasts.map((toast) => <AlertToast key={toast.id} toast={toast} onDismiss={dismiss} onView={onView} />)}
  </aside>, document.body)
}
