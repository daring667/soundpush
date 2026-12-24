import { t, useTranslation } from '@/i18n'
import { useState } from 'react'
import { useParams } from 'react-router-dom'
import useSWR from 'swr'
import { LuEye, LuLock, LuLockOpen, LuTrash2, LuUserCheck } from 'react-icons/lu'

import { api, errorMessage } from '@/api'
import { Button } from '@/components/ui/Button'
import { Card } from '@/components/ui/Card'
import { ConfirmDialog } from '@/components/ui/ConfirmDialog'
import { EmptyState } from '@/components/ui/EmptyState'
import { Modal } from '@/components/ui/Modal'
import { ServiceLogo } from '@/components/ui/ServiceLogo'
import { LoadingStatus, Skeleton } from '@/components/ui/Skeleton'
import { Segmented } from '@/components/ui/Segmented'
import { TextField } from '@/components/ui/TextField'
import { AdminErrorsPanel } from '@/components/admin/AdminErrorsPanel'
import { useOwnerSignIn } from '@/hooks/useOwnerSignIn'
import { serviceLogoId } from '@/lib/constants'
import { formatDateTime, formatNumber } from '@/lib/format'
import type { AdminUserSummary } from '@/types'

export default function Admin() {
  useTranslation()
  const { user: currentUser } = useOwnerSignIn()
  const { userId, errorId } = useParams<'userId' | 'errorId'>()
  const [inspectingId, setInspectingId] = useState<string | null>(userId ?? null)
  const [deletingUser, setDeletingUser] = useState<AdminUserSummary | null>(null)
  const [busyId, setBusyId] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)
  const [tab, setTab] = useState<'users' | 'errors'>(errorId ? 'errors' : 'users')

  const isAdmin = currentUser?.role === 'admin'
  const { data, error, isLoading, mutate } = useSWR(
    isAdmin ? 'admin-users' : null,
    () => api.adminListUsers(),
  )

  if (!isAdmin) {
    return (
      <EmptyState
        title={t("Administrator access required")}
        description={t("Only server administrators can open this page.")}
      />
    )
  }

  async function toggleDisabled(target: AdminUserSummary) {
    setBusyId(target.id)
    setActionError(null)
    try {
      await api.adminUpdateUser(target.id, { disabled: !target.disabled })
      await mutate()
    } catch (err) {
      setActionError(errorMessage(err))
    } finally {
      setBusyId(null)
    }
  }

  async function toggleRole(target: AdminUserSummary) {
    setBusyId(target.id)
    setActionError(null)
    try {
      await api.adminUpdateUser(target.id, { role: target.role === 'admin' ? 'user' : 'admin' })
      await mutate()
    } catch (err) {
      setActionError(errorMessage(err))
    } finally {
      setBusyId(null)
    }
  }

  async function confirmDelete() {
    if (!deletingUser) return
    setBusyId(deletingUser.id)
    setActionError(null)
    try {
      await api.adminDeleteUser(deletingUser.id)
      setDeletingUser(null)
      await mutate()
    } catch (err) {
      setActionError(errorMessage(err))
    } finally {
      setBusyId(null)
    }
  }

  const summary = data?.summary
  const users = data?.users ?? []

  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-col gap-1">
        <h1 className="text-xl font-bold tracking-tight text-text sm:text-[22px]">{t("Administration")}</h1>
        <p className="text-[13.5px] text-text-3">
          {t("Manage registered users, roles, access status, and inspect saved libraries without exposing service credentials.")}
        </p>
      </div>

      <Segmented
        ariaLabel={t("Administration sections")}
        value={tab}
        onChange={(value) => setTab(value as 'users' | 'errors')}
        options={[
          { value: 'users', label: t("Users") },
          { value: 'errors', label: t("Errors") },
        ]}
      />

      {tab === 'users' ? (
        <>
          {actionError && (
            <p role="alert" className="rounded-control bg-danger-soft px-3 py-2 text-sm text-danger">
              {actionError}
            </p>
          )}
          {error && (
            <p role="alert" className="rounded-control bg-danger-soft px-3 py-2 text-sm text-danger">
              {errorMessage(error)}
            </p>
          )}

          {summary && (
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
              <StatCard label={t("Total users")} value={formatNumber(summary.total_users)} />
              <StatCard label={t("Active users")} value={formatNumber(summary.active_users)} />
              <StatCard label={t("Blocked users")} value={formatNumber(summary.disabled_users)} />
              <StatCard label={t("Saved tracks")} value={formatNumber(summary.total_saved_tracks)} />
            </div>
          )}

          {isLoading && !data ? (
            <LoadingStatus label={t("Loading users…")}>
              <Skeleton className="h-48 w-full rounded-card" />
            </LoadingStatus>
          ) : (
            <Card className="overflow-hidden">
              <ul className="divide-y divide-border">
                {users.map((u) => {
                  const isSelf = u.id === currentUser?.id
                  const busy = busyId === u.id
                  return (
                    <li key={u.id} className="flex flex-wrap items-center justify-between gap-4 p-4">
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="text-sm font-bold text-text">{u.display_name || u.username}</span>
                          <span className="font-mono text-xs text-text-3">@{u.username}</span>
                          <span className={u.role === 'admin'
                            ? 'rounded bg-accent-soft px-1.5 py-0.5 font-mono text-[10px] font-bold text-accent'
                            : 'rounded bg-neutral-soft px-1.5 py-0.5 font-mono text-[10px] font-bold text-neutral'}>
                            {u.role === 'admin' ? t("Admin") : t("User")}
                          </span>
                          {u.disabled && (
                            <span className="rounded bg-danger-soft px-1.5 py-0.5 font-mono text-[10px] font-bold text-danger">
                              {t("Blocked")}
                            </span>
                          )}
                        </div>
                        <p className="mt-1 text-xs text-text-3">
                          {t("{{tracks}} tracks · {{accounts}} accounts · {{syncs}} syncs", {
                            tracks: formatNumber(u.saved_tracks_count),
                            accounts: formatNumber(u.accounts_count),
                            syncs: formatNumber(u.sync_jobs_count),
                          })}
                          {u.last_login_at ? ` · ${formatDateTime(u.last_login_at * 1000, { dateStyle: 'medium', timeStyle: 'short' })}` : ''}
                        </p>
                      </div>
                      <div className="flex flex-wrap items-center gap-2">
                        <Button
                          variant="secondary"
                          size="sm"
                          icon={<LuEye className="size-3.5" aria-hidden="true" />}
                          onClick={() => setInspectingId(u.id)}
                        >
                          {t("Details")}
                        </Button>
                        <Button
                          variant="secondary"
                          size="sm"
                          disabled={isSelf || busy}
                          icon={<LuUserCheck className="size-3.5" aria-hidden="true" />}
                          onClick={() => void toggleRole(u)}
                        >
                          {u.role === 'admin' ? t("Make user") : t("Make admin")}
                        </Button>
                        <Button
                          variant="secondary"
                          size="sm"
                          disabled={isSelf || busy}
                          icon={u.disabled ? <LuLockOpen className="size-3.5" aria-hidden="true" /> : <LuLock className="size-3.5" aria-hidden="true" />}
                          onClick={() => void toggleDisabled(u)}
                        >
                          {u.disabled ? t("Unblock") : t("Block")}
                        </Button>
                        <Button
                          variant="ghost"
                          size="sm"
                          disabled={isSelf || busy}
                          aria-label={t("Delete user")}
                          icon={<LuTrash2 className="size-3.5 text-danger" aria-hidden="true" />}
                          onClick={() => setDeletingUser(u)}
                        />
                      </div>
                    </li>
                  )
                })}
              </ul>
            </Card>
          )}
        </>
      ) : (
        <AdminErrorsPanel
          users={users}
          onInspectUser={setInspectingId}
          initialErrorId={errorId}
        />
      )}

      {inspectingId && (
        <AdminUserDetailModal userId={inspectingId} onClose={() => setInspectingId(null)} />
      )}

      <ConfirmDialog
        open={Boolean(deletingUser)}
        title={t("Delete user account?")}
        description={deletingUser
          ? t("This permanently removes {{username}} and all of their saved tracks, service credentials, and sync jobs.", { username: deletingUser.username })
          : ''}
        confirmLabel={t("Delete")}
        danger
        loading={busyId === deletingUser?.id}
        onConfirm={() => void confirmDelete()}
        onCancel={() => setDeletingUser(null)}
      />
    </div>
  )
}

function StatCard({ label, value }: { label: string; value: string }) {
  return (
    <Card className="p-4">
      <p className="text-xs font-medium text-text-3">{label}</p>
      <p className="mt-1 font-mono text-2xl font-bold text-text">{value}</p>
    </Card>
  )
}

function AdminUserDetailModal({ userId, onClose }: { userId: string; onClose: () => void }) {
  useTranslation()
  const [query, setQuery] = useState('')
  const { data, error, isLoading } = useSWR(
    ['admin-user-detail', userId],
    () => api.adminGetUser(userId),
  )
  const { data: libraryData } = useSWR(
    ['admin-user-library', userId, query],
    () => api.adminGetUserLibrary(userId, { q: query, limit: 50 }),
  )

  return (
    <Modal
      open
      onClose={onClose}
      title={data?.user ? `${data.user.display_name || data.user.username} (@${data.user.username})` : t("User details")}
      widthClassName="max-w-3xl"
    >
      {error && <p role="alert" className="text-sm text-danger">{errorMessage(error)}</p>}
      {isLoading && !data ? (
        <LoadingStatus label={t("Loading details…")}>
          <Skeleton className="h-40 w-full rounded-card" />
        </LoadingStatus>
      ) : data ? (
        <div className="flex flex-col gap-5">
          <div>
            <h3 className="mb-2 text-xs font-bold uppercase tracking-wider text-text-3">{t("Connected account labels")}</h3>
            {data.accounts.length === 0 ? (
              <p className="text-xs text-text-3">{t("No configured service accounts.")}</p>
            ) : (
              <div className="flex flex-wrap gap-2">
                {data.accounts.map((acc) => {
                  const logoId = serviceLogoId(acc.provider)
                  return (
                    <span key={acc.id} className="inline-flex items-center gap-1.5 rounded-control border border-border bg-inset px-2.5 py-1 text-xs font-medium text-text">
                      {logoId && <ServiceLogo service={logoId} className="size-3.5" />}
                      {acc.label}
                      <span className={acc.configured ? 'text-success' : 'text-text-3'}>
                        ({acc.configured ? t("Configured") : t("Empty")})
                      </span>
                    </span>
                  )
                })}
              </div>
            )}
          </div>

          <div>
            <h3 className="mb-2 text-xs font-bold uppercase tracking-wider text-text-3">{t("Sync jobs")}</h3>
            {data.sync_jobs.length === 0 ? (
              <p className="text-xs text-text-3">{t("No sync jobs.")}</p>
            ) : (
              <ul className="divide-y divide-border rounded-control border border-border bg-inset">
                {data.sync_jobs.map((job) => (
                  <li key={job.id} className="flex items-center justify-between px-3 py-2 text-xs">
                    <span className="font-medium text-text">{job.name}</span>
                    <span className="text-text-3">{job.mode} · {job.providers}</span>
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div>
            <div className="mb-2 flex items-center justify-between gap-3">
              <h3 className="text-xs font-bold uppercase tracking-wider text-text-3">
                {t("Saved tracks")} ({formatNumber(libraryData?.total ?? data.library.total)})
              </h3>
              <TextField
                label={t("Search tracks")}
                placeholder={t("Filter tracks…")}
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
            </div>
            {(libraryData?.tracks ?? data.library.tracks).length === 0 ? (
              <p className="text-xs text-text-3">{t("No saved tracks.")}</p>
            ) : (
              <ul className="max-h-64 divide-y divide-border overflow-y-auto rounded-control border border-border bg-inset">
                {(libraryData?.tracks ?? data.library.tracks).map((tr) => (
                  <li key={tr.id} className="flex items-center justify-between gap-2 px-3 py-2 text-xs">
                    <span className="truncate font-medium text-text">{tr.title}</span>
                    <span className="truncate text-text-3">{tr.artist}</span>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      ) : null}
    </Modal>
  )
}
