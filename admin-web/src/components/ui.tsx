import { CheckCircle2, Circle, Clock3, CircleSlash, AlertCircle, type LucideIcon } from 'lucide-react'
import type { PaymentStatus } from '../types'
import { paymentLabels } from '../utils/labels'
import type { ReactNode } from 'react'

export function PageHeader({ title, description, actions }: { title: string; description?: string; actions?: ReactNode }) {
  return <div className="page-header">
    <div><h1>{title}</h1>{description && <p>{description}</p>}</div>
    {actions && <div className="page-actions">{actions}</div>}
  </div>
}

export function KpiCard({ icon: Icon, label, value, delta, deltaBad }: { icon: LucideIcon; label: string; value: string; delta?: string; deltaBad?: boolean }) {
  return <div className="kpi-card">
    <div className="kpi-label"><span className="kpi-icon"><Icon size={18} strokeWidth={1.75} /></span>{label}</div>
    <div className="kpi-value">{value}</div>
    {delta && <div className={`kpi-delta ${deltaBad ? 'bad' : ''}`}>{delta}</div>}
  </div>
}

export function Badge({ tone, children }: { tone: 'olive' | 'lemon' | 'danger' | 'muted' | 'expired'; children: ReactNode }) {
  return <span className={`badge ${tone}`}>{children}</span>
}

export function PaymentBadge({ status }: { status: PaymentStatus }) {
  const Icon = status === 'paid' ? CheckCircle2 : status === 'pending' || status === 'expired' ? Clock3 : status === 'cancelled' ? CircleSlash : status === 'needs_review' ? AlertCircle : Circle
  return <span className={`badge payment-${status}`}><Icon size={14} aria-hidden="true" />{paymentLabels[status]}</span>
}

export function ErrorState({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return <div className="alert error" role="alert"><span>{message}</span>{onRetry && <button type="button" className="button secondary small" onClick={onRetry}>Thử lại</button>}</div>
}

export function ProgressBar({ value }: { value: number }) {
  return <div className="progress"><span style={{ width: `${Math.min(100, Math.max(0, value))}%` }} /></div>
}

export function EmptyState({ icon: Icon, title, hint }: { icon: LucideIcon; title: string; hint?: string }) {
  return <div className="empty-state">
    <span className="empty-icon"><Icon size={26} strokeWidth={1.75} /></span>
    <strong>{title}</strong>{hint && <p>{hint}</p>}
  </div>
}

export function Skeleton({ rows = 5 }: { rows?: number }) {
  return <div className="skeleton-list" aria-busy="true" aria-label="Đang tải">{Array.from({ length: rows }, (_, i) => <div className="skeleton-row" key={i} />)}</div>
}

export function Avatar({ name }: { name: string }) {
  return <span className="avatar-sm" aria-hidden="true">{name.trim().charAt(0).toUpperCase() || '?'}</span>
}
