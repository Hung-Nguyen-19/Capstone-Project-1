import { useCallback, useEffect, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { ShieldAlert, X } from 'lucide-react'
import { AlertEntry, AlertRecord, alertDeviceLabel, createNotificationFeedTracker, notificationIsCurrent } from './alertData'

type Toast = AlertEntry & { expiresAt: number }
const DURATION = 12_000

function AlertToast({ toast, devices, onDismiss, onView }: { toast: Toast; devices: AlertRecord[]; onDismiss: (id: string) => void; onView: (entry: AlertEntry) => void }) {
  useEffect(() => {
    const timer = setTimeout(() => onDismiss(toast.id), Math.max(0, toast.expiresAt - Date.now()))
    return () => clearTimeout(timer)
  }, [toast.id, toast.expiresAt, onDismiss])
  const severity = String(toast.record.severity || 'info').toLowerCase()
  const open = () => { onView(toast); onDismiss(toast.id) }
  return <article className={`alert-toast toast-${severity}`} role="button" tabIndex={0}
    aria-label={`View alert details for ${toast.record.device || 'Network scope'}`} onClick={open}
    onKeyDown={(event) => { if (event.target === event.currentTarget && (event.key === 'Enter' || event.key === ' ')) { event.preventDefault(); open() } }}>
    <div className="toast-heading"><ShieldAlert size={17} /><span>{toast.notificationKind === 'reminder' ? 'Still active' : 'New alert'}</span><b>{severity}</b><button className="icon-button" aria-label="Dismiss notification" onClick={(event) => { event.stopPropagation(); onDismiss(toast.id) }}><X size={15} /></button></div>
    <strong className="toast-device">{alertDeviceLabel(toast.record, devices)}</strong>
    <p className="toast-message" title={String(toast.record.message || toast.record.field || '')}>{toast.record.message || toast.record.field || toast.record.event_type || 'New observation'}</p>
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
    const now = Date.now()
    setToasts((items) => [...incoming.map((entry) => ({ ...entry, expiresAt: now + DURATION })), ...items.filter((item) => item.expiresAt > now && notificationIsCurrent(item, snapshot))].slice(0, 3))
  }, [snapshot])
  return createPortal(<aside className="alert-notifications" aria-label="Live alert notifications" aria-live="polite" aria-relevant="additions" aria-atomic="false">
    {toasts.map((toast) => <AlertToast key={toast.id} toast={toast} devices={snapshot?.devices || []} onDismiss={dismiss} onView={onView} />)}
  </aside>, document.body)
}
