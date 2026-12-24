import { t, useTranslation } from '@/i18n'
import { useEffect, useState } from 'react'
import useSWR from 'swr'
import { LuCheck, LuChevronDown, LuChevronRight, LuRefreshCw } from 'react-icons/lu'

import { api, errorMessage } from '@/api'
import { Button } from '@/components/ui/Button'
import { Card } from '@/components/ui/Card'
import { CopyButton } from '@/components/ui/CopyButton'
import { EmptyState } from '@/components/ui/EmptyState'
import { SelectField } from '@/components/ui/SelectField'
import { ServiceLogo } from '@/components/ui/ServiceLogo'
import { LoadingStatus, Skeleton } from '@/components/ui/Skeleton'
import { TextField } from '@/components/ui/TextField'
import { serviceLogoId, tagLabel } from '@/lib/constants'
import { formatDateTime, formatInterval, formatNumber } from '@/lib/format'
import { cn } from '@/lib/cn'
import type { AdminErrorEvent, AdminUserSummary } from '@/types'

interface AdminErrorsPanelProps {
  users: AdminUserSummary[]
  onInspectUser: (userId: string) => void
  initialErrorId?: string
}

const PERIOD_SECONDS: Record<string, number | null> = {
  '1h': 3600,
  '24h': 86400,
  '7d': 7 * 86400,
  '30d': 30 * 86400,
  all: null,
}

function periodFrom(period: string): number | undefined {
  const seconds = PERIOD_SECONDS[period]
  if (seconds === null || seconds === undefined) return undefined
  return Math.floor(Date.now() / 1000) - seconds
}

function levelTone(level: string): string {
  if (level === 'critical' || level === 'error') return 'bg-danger-soft text-danger'
  if (level === 'warning') return 'bg-warning-soft text-warning'
  return 'bg-neutral-soft text-neutral'
}

function formatTimestamp(ts: number): string {
  return formatDateTime(ts * 1000, { dateStyle: 'medium', timeStyle: 'medium' })
}

export function AdminErrorsPanel({ users, onInspectUser, initialErrorId }: AdminErrorsPanelProps) {
  useTranslation()
  const [level, setLevel] = useState('')
  const [provider, setProvider] = useState('')
  const [userId, setUserId] = useState('')
  const [period, setPeriod] = useState(initialErrorId ? 'all' : '24h')
  const [fromTs, setFromTs] = useState<number | undefined>(() => (initialErrorId ? undefined : periodFrom('24h')))
  const [search, setSearch] = useState(initialErrorId ?? '')
  const [debouncedSearch, setDebouncedSearch] = useState('')
  const [fingerprint, setFingerprint] = useState('')
  const [page, setPage] = useState(1)
  const [actionError, setActionError] = useState<string | null>(null)
  const [busyGroup, setBusyGroup] = useState<string | null>(null)
  const [testBusy, setTestBusy] = useState(false)
  const [testNotice, setTestNotice] = useState<string | null>(null)

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedSearch(search.trim())
      setPage(1)
    }, 250)
    return () => window.clearTimeout(timer)
  }, [search])

  const { data: summary, mutate: mutateSummary } = useSWR(
    'admin-errors-summary',
    () => api.adminErrorSummary(24),
  )
  const { data: alertStatus, mutate: mutateAlertStatus } = useSWR(
    'admin-alert-status',
    () => api.adminAlertStatus(),
  )

  const listKey = ['admin-errors', level, provider, userId, fromTs ?? 'all', debouncedSearch, page, fingerprint]
  const { data, error, isLoading, mutate } = useSWR(
    listKey,
    () => api.adminListErrors({
      level: level || undefined,
      provider: provider || undefined,
      user_id: userId || undefined,
      q: debouncedSearch || undefined,
      from: fromTs ? String(fromTs) : undefined,
      page,
      limit: 50,
      fingerprint: fingerprint || undefined,
    }),
  )

  function changePeriod(next: string) {
    setPeriod(next)
    setFromTs(periodFrom(next))
    setPage(1)
  }

  function refresh() {
    if (period !== 'all') setFromTs(periodFrom(period))
    void mutate()
    void mutateSummary()
  }

  async function acknowledgeGroup(groupFingerprint: string) {
    setBusyGroup(groupFingerprint)
    setActionError(null)
    try {
      await api.adminAcknowledgeFingerprints([groupFingerprint])
      await mutate()
      await mutateSummary()
    } catch (err) {
      setActionError(errorMessage(err))
    } finally {
      setBusyGroup(null)
    }
  }

  async function refreshAll() {
    await mutate()
    await mutateSummary()
    await mutateAlertStatus()
  }

  async function sendTestAlert() {
    setTestBusy(true)
    setActionError(null)
    setTestNotice(null)
    try {
      await api.adminSendTestAlert()
      setTestNotice(t('Test message sent.'))
      await mutateAlertStatus()
    } catch (err) {
      setActionError(errorMessage(err))
      await mutateAlertStatus()
    } finally {
      setTestBusy(false)
    }
  }

  const alertState = !alertStatus
    ? 'loading'
    : alertStatus.active
      ? 'active'
      : !alertStatus.enabled
        ? 'disabled'
        : 'unconfigured'
  const alertStatusLabel = alertState === 'active'
    ? t('Active')
    : alertState === 'disabled'
      ? t('Disabled')
      : alertState === 'unconfigured'
        ? t('Not configured')
        : t('Loading…')
  const alertStatusTone = alertState === 'active'
    ? 'bg-success-soft text-success'
    : alertState === 'unconfigured'
      ? 'bg-warning-soft text-warning'
      : 'bg-neutral-soft text-text-3'

  const providerOptions = [
    { value: '', label: t('All services') },
    ...['spotify', 'yandex', 'ytmusic', 'soundcloud'].map((id) => ({
      value: id,
      label: tagLabel(id),
    })),
  ]
  const userOptions = [
    { value: '', label: t('All users') },
    ...users.map((user) => ({
      value: user.id,
      label: user.display_name ? `${user.display_name} (@${user.username})` : `@${user.username}`,
    })),
  ]
  const levelOptions = [
    { value: '', label: t('All levels') },
    { value: 'error', label: t('Error') },
    { value: 'warning', label: t('Warning') },
    { value: 'critical', label: t('Critical') },
    { value: 'info', label: t('Info') },
  ]
  const periodOptions = [
    { value: '1h', label: t('Last hour') },
    { value: '24h', label: t('Last 24 hours') },
    { value: '7d', label: t('Last 7 days') },
    { value: '30d', label: t('Last 30 days') },
    { value: 'all', label: t('All time') },
  ]

  const servicesAffected = summary
    ? Object.entries(summary.by_provider).filter(([key]) => key).length
    : 0
  const topCode = summary
    ? Object.entries(summary.by_error_code).sort((a, b) => b[1] - a[1])[0]?.[0]
    : undefined

  return (
    <div className="flex flex-col gap-4">
      {actionError && (
        <p role="alert" className="rounded-control bg-danger-soft px-3 py-2 text-sm text-danger">
          {actionError}
        </p>
      )}

      <Card className="p-4" data-alert-status={alertState}>
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-sm font-bold text-text">{t('Telegram alerts')}</h2>
              <span className={cn('rounded px-1.5 py-0.5 text-[10px] font-bold', alertStatusTone)}>
                {alertStatusLabel}
              </span>
            </div>
            {alertStatus && (
              <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-text-3">
                <span>{t('Minimum level: {{level}}', { level: alertStatus.min_level })}</span>
                <span aria-hidden="true">·</span>
                <span>{t('Aggregation window: {{window}}', { window: formatInterval(alertStatus.cooldown_seconds) })}</span>
                <span aria-hidden="true">·</span>
                <span>{t('Pending repeats: {{count}}', { count: formatNumber(alertStatus.pending_events) })}</span>
                {alertStatus.last_sent_at !== null && (
                  <>
                    <span aria-hidden="true">·</span>
                    <span>{t('Last sent: {{dateTime}}', { dateTime: formatTimestamp(alertStatus.last_sent_at) })}</span>
                  </>
                )}
                {alertStatus.last_test_at !== null && (
                  <>
                    <span aria-hidden="true">·</span>
                    <span>{t('Last test: {{dateTime}}', { dateTime: formatTimestamp(alertStatus.last_test_at) })}</span>
                  </>
                )}
              </p>
            )}
            {alertStatus?.last_error && (
              <p role="alert" className="mt-2 break-words rounded-control bg-danger-soft px-2 py-1 text-xs text-danger">
                {t('Last error: {{message}}', { message: alertStatus.last_error })}
              </p>
            )}
            {testNotice && (
              <p role="status" className="mt-2 text-xs font-medium text-success">{testNotice}</p>
            )}
          </div>
          <Button
            variant="secondary"
            size="sm"
            loading={testBusy}
            disabled={!alertStatus?.test_available}
            onClick={() => void sendTestAlert()}
          >
            {t('Send test Telegram message')}
          </Button>
        </div>
      </Card>

      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        <ErrorStatCard label={t('Errors (24h)')} value={formatNumber(summary?.total ?? 0)} />
        <ErrorStatCard label={t('Unacknowledged')} value={formatNumber(summary?.unacknowledged ?? 0)} />
        <ErrorStatCard label={t('Services affected')} value={formatNumber(servicesAffected)} />
        <ErrorStatCard label={t('Top error code')} value={topCode || t('None')} mono />
      </div>

      <Card className="p-4">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <SelectField
            label={t('User')}
            value={userId}
            options={userOptions}
            onChange={(event) => { setUserId(event.target.value); setPage(1) }}
          />
          <SelectField
            label={t('Service')}
            value={provider}
            options={providerOptions}
            onChange={(event) => { setProvider(event.target.value); setPage(1) }}
          />
          <SelectField
            label={t('Level')}
            value={level}
            options={levelOptions}
            onChange={(event) => { setLevel(event.target.value); setPage(1) }}
          />
          <SelectField
            label={t('Period')}
            value={period}
            options={periodOptions}
            onChange={(event) => changePeriod(event.target.value)}
          />
        </div>
        <div className="mt-3 flex flex-col gap-3 sm:flex-row sm:items-end">
          <div className="min-w-0 flex-1">
            <TextField
              label={t('Search errors')}
              placeholder={t('Search by error ID, message, route…')}
              value={search}
              onChange={(event) => setSearch(event.target.value)}
            />
          </div>
          <Button
            variant="secondary"
            icon={<LuRefreshCw className="size-3.5" aria-hidden="true" />}
            onClick={() => refresh()}
          >
            {t('Refresh')}
          </Button>
        </div>
        {fingerprint && (
          <div className="mt-3 flex flex-wrap items-center gap-2 text-xs text-text-3">
            <span>{t('Filtered by group')}:</span>
            <span className="font-mono text-text-2">{fingerprint.slice(0, 12)}</span>
            <Button variant="ghost" size="sm" onClick={() => { setFingerprint(''); setPage(1) }}>
              {t('Clear filter')}
            </Button>
          </div>
        )}
      </Card>

      {error && (
        <p role="alert" className="rounded-control bg-danger-soft px-3 py-2 text-sm text-danger">
          {errorMessage(error)}
        </p>
      )}

      {data && data.groups.length > 0 && (
        <Card className="overflow-hidden">
          <div className="flex items-center justify-between gap-3 border-b border-border px-4 py-3">
            <h2 className="text-sm font-bold text-text">{t('Grouped issues')}</h2>
            <span className="text-xs text-text-3">{formatNumber(data.groups.length)}</span>
          </div>
          <ul className="divide-y divide-border">
            {data.groups.slice(0, 10).map((group) => {
              const logoId = group.provider ? serviceLogoId(group.provider) : null
              const active = fingerprint === group.fingerprint
              return (
                <li key={group.fingerprint} data-error-group={group.fingerprint} className={cn('flex flex-wrap items-start justify-between gap-3 px-4 py-3', active && 'bg-accent-soft/40')}>
                  <button
                    type="button"
                    className="min-w-0 flex-1 text-start"
                    onClick={() => { setFingerprint(active ? '' : group.fingerprint); setPage(1) }}
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <span className={cn('rounded px-1.5 py-0.5 font-mono text-[10px] font-bold uppercase', levelTone(group.level))}>
                        {group.level}
                      </span>
                      {logoId && <ServiceLogo service={logoId} className="size-3.5" />}
                      <span className="font-mono text-xs font-semibold text-text-2">{group.error_code || t('Unknown')}</span>
                      <span className="rounded bg-neutral-soft px-1.5 py-0.5 font-mono text-[10px] font-bold text-neutral">
                        ×{formatNumber(group.count)}
                      </span>
                      {group.acknowledged && (
                        <span className="rounded bg-success-soft px-1.5 py-0.5 font-mono text-[10px] font-bold text-success">
                          {t('Acknowledged')}
                        </span>
                      )}
                    </div>
                    <p className="mt-1 line-clamp-2 break-words text-sm text-text">{group.message || t('No message')}</p>
                    <p className="mt-1 text-xs text-text-3">
                      {formatTimestamp(group.last_seen)} · <span className="font-mono">{group.error_id}</span>
                    </p>
                  </button>
                  <Button
                    variant="secondary"
                    size="sm"
                    loading={busyGroup === group.fingerprint}
                    disabled={group.acknowledged}
                    icon={<LuCheck className="size-3.5" aria-hidden="true" />}
                    onClick={() => void acknowledgeGroup(group.fingerprint)}
                  >
                    {t('Acknowledge group')}
                  </Button>
                </li>
              )
            })}
          </ul>
        </Card>
      )}

      {isLoading && !data ? (
        <LoadingStatus label={t('Loading errors…')}>
          <Skeleton className="h-48 w-full rounded-card" />
        </LoadingStatus>
      ) : data && data.items.length === 0 ? (
        <EmptyState
          title={t('No errors found')}
          description={t('Try changing the filters or time period.')}
        />
      ) : data ? (
        <Card className="overflow-hidden">
          <ul className="divide-y divide-border">
            {data.items.map((event) => (
              <AdminErrorRow
                key={event.id}
                event={event}
                onInspectUser={onInspectUser}
                onChanged={() => void refreshAll()}
              />
            ))}
          </ul>
          <div className="flex flex-wrap items-center justify-between gap-3 border-t border-border px-4 py-3 text-xs text-text-3">
            <span>{t('{{total}} errors', { total: formatNumber(data.total) })}</span>
            <div className="flex items-center gap-2">
              <Button variant="secondary" size="sm" disabled={page <= 1} onClick={() => setPage((p) => Math.max(1, p - 1))}>
                {t('Previous')}
              </Button>
              <span>{t('Page {{page}} of {{pages}}', { page: data.page, pages: data.pages })}</span>
              <Button variant="secondary" size="sm" disabled={page >= data.pages} onClick={() => setPage((p) => p + 1)}>
                {t('Next')}
              </Button>
            </div>
          </div>
        </Card>
      ) : null}
    </div>
  )
}

function ErrorStatCard({ label, value, mono }: { label: string; value: string; mono?: boolean }) {
  return (
    <Card className="p-4">
      <p className="text-xs font-medium text-text-3">{label}</p>
      <p className={cn('mt-1 truncate text-2xl font-bold text-text', mono ? 'font-mono text-lg' : 'font-mono')}>{value}</p>
    </Card>
  )
}

function AdminErrorRow({
  event,
  onInspectUser,
  onChanged,
}: {
  event: AdminErrorEvent
  onInspectUser: (userId: string) => void
  onChanged: () => void
}) {
  useTranslation()
  const [expanded, setExpanded] = useState(false)
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState<string | null>(null)
  const { data: detail, isLoading: detailLoading, mutate: mutateDetail } = useSWR(
    expanded ? ['admin-error-detail', event.id] : null,
    () => api.adminGetError(event.id),
  )
  const logoId = event.provider ? serviceLogoId(event.provider) : null
  const current = detail ?? event

  async function acknowledge() {
    setBusy(true)
    setActionError(null)
    try {
      const updated = await api.adminAcknowledgeError(event.id)
      await mutateDetail(updated, { revalidate: false })
      onChanged()
    } catch (err) {
      setActionError(errorMessage(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <li data-error-row={event.error_id} className="px-4 py-3">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <button
          type="button"
          className="flex min-w-0 flex-1 items-start gap-2 text-start"
          aria-expanded={expanded}
          onClick={() => setExpanded((value) => !value)}
        >
          <span className="mt-0.5 text-text-3" aria-hidden="true">
            {expanded ? <LuChevronDown className="size-4" /> : <LuChevronRight className="size-4" />}
          </span>
          <div className="min-w-0 flex-1">
            <div className="flex flex-wrap items-center gap-2">
              <span className={cn('rounded px-1.5 py-0.5 font-mono text-[10px] font-bold uppercase', levelTone(event.level))}>
                {event.level}
              </span>
              {logoId && <ServiceLogo service={logoId} className="size-3.5" />}
              <span className="font-mono text-xs font-semibold text-text-2">{event.error_code || t('Unknown')}</span>
              {event.status_code && (
                <span className="rounded bg-neutral-soft px-1.5 py-0.5 font-mono text-[10px] font-bold text-neutral">
                  {t('HTTP {{status}}', { status: event.status_code })}
                </span>
              )}
              {event.acknowledged && (
                <span className="rounded bg-success-soft px-1.5 py-0.5 font-mono text-[10px] font-bold text-success">
                  {t('Acknowledged')}
                </span>
              )}
            </div>
            <p className="mt-1 break-words text-sm text-text">{event.message || t('No message')}</p>
            <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-text-3">
              <span>{formatTimestamp(event.ts)}</span>
              <span aria-hidden="true">·</span>
              <span className="font-mono">{event.error_id}</span>
              {event.route && (
                <>
                  <span aria-hidden="true">·</span>
                  <span className="font-mono">{event.method ? `${event.method} ` : ''}{event.route}</span>
                </>
              )}
            </p>
          </div>
        </button>
        <div className="flex flex-wrap items-center gap-2">
          <CopyButton value={event.error_id} label={t('Copy ID')} />
          {event.user_id && (
            <Button variant="secondary" size="sm" onClick={() => onInspectUser(event.user_id!)}>
              {event.user_login ? `@${event.user_login}` : t('View user')}
            </Button>
          )}
          <Button
            variant="secondary"
            size="sm"
            loading={busy}
            disabled={event.acknowledged}
            icon={<LuCheck className="size-3.5" aria-hidden="true" />}
            onClick={() => void acknowledge()}
          >
            {t('Acknowledge')}
          </Button>
        </div>
      </div>
      {actionError && (
        <p role="alert" className="mt-2 text-xs text-danger">{actionError}</p>
      )}
      {expanded && (
        <div className="mt-3 flex flex-col gap-2 rounded-control border border-border bg-inset p-3 text-xs">
          {detailLoading && !detail ? (
            <p className="text-text-3">{t('Loading details…')}</p>
          ) : (
            <>
              <dl className="grid grid-cols-1 gap-x-4 gap-y-1 text-text-3 sm:grid-cols-2">
                <div><dt className="inline font-semibold">{t('Fingerprint')}: </dt><dd className="inline break-all font-mono">{current.fingerprint}</dd></div>
                <div><dt className="inline font-semibold">{t('Profile ID')}: </dt><dd className="inline break-all font-mono">{current.profile_id || '—'}</dd></div>
                <div><dt className="inline font-semibold">{t('User ID')}: </dt><dd className="inline break-all font-mono">{current.user_id || '—'}</dd></div>
                <div><dt className="inline font-semibold">{t('Alerted')}: </dt><dd className="inline">{current.alerted_at ? formatTimestamp(current.alerted_at) : t('Not sent')}</dd></div>
              </dl>
              <div>
                <h4 className="mb-1 font-semibold text-text-2">{t('Details')}</h4>
                <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-words rounded bg-surface p-2 font-mono text-[11px] text-text-2">{current.detail || t('No details recorded.')}</pre>
              </div>
              {current.metadata && Object.keys(current.metadata).length > 0 && (
                <div>
                  <h4 className="mb-1 font-semibold text-text-2">{t('Metadata')}</h4>
                  <pre className="max-h-48 overflow-auto whitespace-pre-wrap break-words rounded bg-surface p-2 font-mono text-[11px] text-text-2">{JSON.stringify(current.metadata, null, 2)}</pre>
                </div>
              )}
            </>
          )}
        </div>
      )}
    </li>
  )
}
