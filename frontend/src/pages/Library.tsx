import { t, useTranslation } from '@/i18n'
import { useEffect, useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import useSWR from 'swr'
import {
  LuDownload,
  LuMusic2,
  LuPencil,
  LuPlus,
  LuSearch,
  LuTrash2,
  LuUpload,
} from 'react-icons/lu'

import { api, errorMessage } from '@/api'
import { Button } from '@/components/ui/Button'
import { Card } from '@/components/ui/Card'
import { CoverArt } from '@/components/ui/CoverArt'
import { EmptyState } from '@/components/ui/EmptyState'
import { FIELD_INPUT_CLASSES } from '@/components/ui/fieldStyles'
import { Modal } from '@/components/ui/Modal'
import { SelectField } from '@/components/ui/SelectField'
import { ServiceLogo } from '@/components/ui/ServiceLogo'
import { LoadingStatus, Skeleton } from '@/components/ui/Skeleton'
import { TextField } from '@/components/ui/TextField'
import { Toggle } from '@/components/ui/Toggle'
import { useAccounts } from '@/hooks/useAccounts'
import { useFeature } from '@/hooks/useAppEnvironment'
import { useProviderPlaylists } from '@/hooks/useProviderPlaylists'
import { canBeSyncSource, canSyncAccount } from '@/lib/accountCapabilities'
import { serviceLogoId, tagLabel } from '@/lib/constants'
import { formatDuration, formatNumber } from '@/lib/format'
import type { Account, LibraryAddInput, LibraryTrack } from '@/types'

const PAGE_LIMIT = 50

export default function Library() {
  useTranslation()
  const importsEnabled = useFeature('imports')
  const navigate = useNavigate()
  const { accounts } = useAccounts()
  const [query, setQuery] = useState('')
  const [provider, setProvider] = useState('')
  const [offset, setOffset] = useState(0)
  const [selectedIds, setSelectedIds] = useState<Set<string>>(() => new Set())
  const [banner, setBanner] = useState<string | null>(null)
  const [actionError, setActionError] = useState<string | null>(null)

  const [editingTrack, setEditingTrack] = useState<LibraryTrack | null>(null)
  const [addingOpen, setAddingOpen] = useState(false)
  const [importOpen, setImportOpen] = useState(false)
  const [exportOpen, setExportOpen] = useState(false)

  const { data, error, isLoading, mutate } = useSWR(
    ['library', query, provider, offset],
    () => api.listLibrary({ q: query, provider, offset, limit: PAGE_LIMIT }),
  )

  const tracks = data?.tracks ?? []
  const total = data?.total ?? 0
  const pageCount = Math.ceil(total / PAGE_LIMIT)
  const currentPage = Math.floor(offset / PAGE_LIMIT) + 1
  const visiblePages = Array.from({ length: pageCount }, (_, index) => index + 1)
    .filter((page) => page === 1 || page === pageCount || Math.abs(page - currentPage) <= 2)
  const pageItems: Array<number | 'ellipsis'> = []
  visiblePages.forEach((page, index) => {
    if (index > 0 && page - visiblePages[index - 1] > 1) pageItems.push('ellipsis')
    pageItems.push(page)
  })
  const readableAccounts = useMemo(
    () => (accounts ?? []).filter(canBeSyncSource),
    [accounts],
  )
  const writableAccounts = useMemo(
    () => (accounts ?? []).filter(canSyncAccount),
    [accounts],
  )

  function toggleSelected(id: string) {
    setSelectedIds((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  function togglePageSelection() {
    const pageIds = tracks.map((tr) => tr.id)
    const allSelected = pageIds.length > 0 && pageIds.every((id) => selectedIds.has(id))
    setSelectedIds((prev) => {
      const next = new Set(prev)
      for (const id of pageIds) {
        if (allSelected) next.delete(id)
        else next.add(id)
      }
      return next
    })
  }

  async function removeTrack(id: string) {
    setActionError(null)
    try {
      await api.deleteLibraryTrack(id)
      setSelectedIds((prev) => {
        const next = new Set(prev)
        next.delete(id)
        return next
      })
      await mutate()
    } catch (err) {
      setActionError(errorMessage(err))
    }
  }

  const providerOptions = [
    { value: '', label: t("All services") },
    { value: 'spotify', label: 'Spotify' },
    { value: 'yandex', label: 'Яндекс Музыка' },
    { value: 'ytmusic', label: 'YouTube Music' },
    { value: 'soundcloud', label: 'SoundCloud' },
    { value: 'manual', label: t("Manual") },
  ]

  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="flex flex-col gap-1">
          <h1 className="text-xl font-bold tracking-tight text-text sm:text-[22px]">{t("Library")}</h1>
          <p className="text-[13.5px] text-text-3">
            {t("Your personal saved tracks collection. Import from connected playlists, edit metadata, and export to any service.")}
          </p>
        </div>
        <div className="flex flex-wrap gap-2">
          <Button
            variant="secondary"
            icon={<LuPlus className="size-4" aria-hidden="true" />}
            onClick={() => setAddingOpen(true)}
          >
            {t("Add track")}
          </Button>
          <Button
            variant="secondary"
            icon={<LuDownload className="size-4" aria-hidden="true" />}
            disabled={readableAccounts.length === 0}
            onClick={() => setImportOpen(true)}
          >
            {t("Import from playlist")}
          </Button>
          {importsEnabled && (
            <Button
              icon={<LuUpload className="size-4" aria-hidden="true" />}
              disabled={total === 0 || writableAccounts.length === 0}
              onClick={() => setExportOpen(true)}
            >
              {selectedIds.size > 0
                ? t("Export selected ({{count}})", { count: selectedIds.size })
                : t("Export to playlist")}
            </Button>
          )}
        </div>
      </div>

      {banner && (
        <p role="status" className="rounded-control bg-success-soft px-3 py-2 text-sm text-success">
          {banner}
        </p>
      )}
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

      <Card className="p-4">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-[minmax(0,1fr)_220px]">
          <div className="flex min-w-0 flex-col gap-1.5">
            <label htmlFor="library-search" className="text-[12.5px] font-semibold text-text-2">
              {t("Search tracks")}
            </label>
            <div className="relative h-11 md:h-[42px]">
              <LuSearch className="pointer-events-none absolute start-3 top-1/2 size-4 -translate-y-1/2 text-text-3" aria-hidden="true" />
              <input
                id="library-search"
                type="search"
                placeholder={t("Search by title, artist, album, ISRC…")}
                value={query}
                onChange={(e) => { setQuery(e.target.value); setOffset(0) }}
                className={`${FIELD_INPUT_CLASSES} ps-9`}
              />
            </div>
          </div>
          <SelectField
            label={t("Filter by service")}
            value={provider}
            onChange={(e) => { setProvider(e.target.value); setOffset(0) }}
            options={providerOptions}
          />
        </div>
        {(query || provider) && (
          <div className="mt-2 flex justify-end">
            <Button
              variant="ghost"
              size="sm"
              onClick={() => { setQuery(''); setProvider(''); setOffset(0) }}
            >
              {t("Clear filters")}
            </Button>
          </div>
        )}
      </Card>

      {isLoading && !data ? (
        <LoadingStatus label={t("Loading library…")}>
          <Skeleton className="h-48 w-full rounded-card" />
        </LoadingStatus>
      ) : tracks.length === 0 ? (
        <EmptyState
          title={query || provider ? t("No matching tracks") : t("Your library is empty")}
          description={t("Add tracks manually or import tracks from any connected playlist.")}
        />
      ) : (
        <Card className="overflow-hidden">
          <div className="grid grid-cols-[1fr_auto] items-center gap-x-3 gap-y-2 border-b border-border px-4 py-2.5 text-xs text-text-3 md:grid-cols-[auto_1fr_auto]">
            <label className="inline-flex cursor-pointer items-center gap-2 font-medium text-text-2">
              <input
                type="checkbox"
                checked={tracks.length > 0 && tracks.every((tr) => selectedIds.has(tr.id))}
                onChange={togglePageSelection}
              />
              {t("Select page")}
            </label>
            {pageCount > 1 && (
              <nav aria-label={t("Page")} className="col-span-2 flex items-center justify-center gap-1 md:col-span-1">
                <Button
                  variant="ghost"
                  size="sm"
                  aria-label={t("Previous")}
                  disabled={currentPage === 1}
                  onClick={() => setOffset((currentPage - 2) * PAGE_LIMIT)}
                >
                  {t("Previous")}
                </Button>
                {pageItems.map((page, index) => page === 'ellipsis' ? (
                  <span key={`ellipsis-${index}`} aria-hidden="true" className="px-1 text-text-3">…</span>
                ) : (
                  <Button
                    key={page}
                    variant={page === currentPage ? 'primary' : 'ghost'}
                    size="sm"
                    aria-label={`${t("Page")} ${formatNumber(page)}`}
                    aria-current={page === currentPage ? 'page' : undefined}
                    className="min-w-8 px-2 font-mono"
                    onClick={() => setOffset((page - 1) * PAGE_LIMIT)}
                  >
                    {formatNumber(page)}
                  </Button>
                ))}
                <Button
                  variant="ghost"
                  size="sm"
                  aria-label={t("Next")}
                  disabled={currentPage === pageCount}
                  onClick={() => setOffset(currentPage * PAGE_LIMIT)}
                >
                  {t("Next")}
                </Button>
              </nav>
            )}
            <span className="text-end">
              {t("Showing {{start}}–{{end}} of {{total}}", {
                start: formatNumber(offset + 1),
                end: formatNumber(Math.min(offset + PAGE_LIMIT, total)),
                total: formatNumber(total),
              })}
            </span>
          </div>
          <ul className="divide-y divide-border">
            {tracks.map((track) => {
              const logoId = track.provider ? serviceLogoId(track.provider) : null
              return (
                <li key={track.id} className="flex flex-wrap items-center gap-3 px-4 py-3 sm:flex-nowrap">
                  <input
                    type="checkbox"
                    aria-label={track.title}
                    checked={selectedIds.has(track.id)}
                    onChange={() => toggleSelected(track.id)}
                  />
                  {track.album_art ? (
                    <CoverArt image={track.album_art} className="size-10 shrink-0 rounded-control" />
                  ) : (
                    <div className="grid size-10 shrink-0 place-items-center rounded-control bg-inset text-text-3">
                      <LuMusic2 className="size-4" aria-hidden="true" />
                    </div>
                  )}
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <span className="truncate text-sm font-semibold text-text">{track.title}</span>
                      {logoId && <ServiceLogo service={logoId} className="size-3.5 shrink-0" />}
                    </div>
                    <p className="truncate text-xs text-text-3">
                      {[track.artist, track.album, track.isrc ? `ISRC: ${track.isrc}` : ''].filter(Boolean).join(' · ') || tagLabel(track.provider || 'manual')}
                    </p>
                    {track.notes && (
                      <p className="mt-0.5 truncate text-xs text-text-2">{track.notes}</p>
                    )}
                  </div>
                  <div className="flex items-center gap-2 text-xs text-text-3">
                    {track.duration_ms ? <span className="font-mono">{formatDuration(track.duration_ms / 1000)}</span> : null}
                    <Button
                      variant="ghost"
                      size="sm"
                      aria-label={t("Edit track")}
                      icon={<LuPencil className="size-3.5" aria-hidden="true" />}
                      onClick={() => setEditingTrack(track)}
                    />
                    <Button
                      variant="ghost"
                      size="sm"
                      aria-label={t("Remove track")}
                      icon={<LuTrash2 className="size-3.5 text-danger" aria-hidden="true" />}
                      onClick={() => void removeTrack(track.id)}
                    />
                  </div>
                </li>
              )
            })}
          </ul>
        </Card>
      )}

      {(addingOpen || editingTrack) && (
        <TrackFormModal
          track={editingTrack}
          onClose={() => { setAddingOpen(false); setEditingTrack(null) }}
          onSaved={async () => {
            setAddingOpen(false)
            setEditingTrack(null)
            await mutate()
          }}
        />
      )}

      {importOpen && (
        <ImportFromPlaylistModal
          accounts={readableAccounts}
          onClose={() => setImportOpen(false)}
          onImported={async (added, skipped, name) => {
            setImportOpen(false)
            setBanner(t("Imported {{added}} tracks from {{name}} ({{skipped}} already saved).", { added, skipped, name }))
            await mutate()
          }}
        />
      )}

      {importsEnabled && exportOpen && (
        <ExportLibraryModal
          accounts={writableAccounts}
          selectedIds={[...selectedIds]}
          totalCount={total}
          onClose={() => setExportOpen(false)}
          onExported={(jobId) => {
            setExportOpen(false)
            navigate(`/playlists/create/${jobId}`)
          }}
        />
      )}
    </div>
  )
}

function TrackFormModal({
  track,
  onClose,
  onSaved,
}: {
  track: LibraryTrack | null
  onClose: () => void
  onSaved: () => Promise<void>
}) {
  useTranslation()
  const [title, setTitle] = useState(track?.title ?? '')
  const [artist, setArtist] = useState(track?.artist ?? '')
  const [album, setAlbum] = useState(track?.album ?? '')
  const [isrc, setIsrc] = useState(track?.isrc ?? '')
  const [sourceUrl, setSourceUrl] = useState(track?.source_url ?? '')
  const [notes, setNotes] = useState(track?.notes ?? '')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function submit(e: React.FormEvent) {
    e.preventDefault()
    setSaving(true)
    setError(null)
    const payload: LibraryAddInput = {
      title: title.trim(),
      artist: artist.trim(),
      album: album.trim(),
      isrc: isrc.trim(),
      source_url: sourceUrl.trim(),
      notes: notes.trim(),
      provider: track?.provider || 'manual',
    }
    try {
      if (track) await api.updateLibraryTrack(track.id, payload)
      else await api.addToLibrary(payload)
      await onSaved()
    } catch (err) {
      setError(errorMessage(err))
      setSaving(false)
    }
  }

  return (
    <Modal
      open
      onClose={onClose}
      title={track ? t("Edit track") : t("Add track")}
    >
      <form onSubmit={submit} className="flex flex-col gap-4">
        <TextField label={t("Title")} value={title} onChange={(e) => setTitle(e.target.value)} required />
        <TextField label={t("Artist")} value={artist} onChange={(e) => setArtist(e.target.value)} />
        <TextField label={t("Album")} value={album} onChange={(e) => setAlbum(e.target.value)} />
        <TextField label={t("ISRC")} value={isrc} onChange={(e) => setIsrc(e.target.value)} />
        <TextField label={t("Link")} value={sourceUrl} onChange={(e) => setSourceUrl(e.target.value)} />
        <TextField label={t("Notes")} value={notes} onChange={(e) => setNotes(e.target.value)} />
        {error && <p role="alert" className="text-sm text-danger">{error}</p>}
        <div className="flex justify-end gap-2">
          <Button type="button" variant="secondary" onClick={onClose}>{t("Cancel")}</Button>
          <Button type="submit" loading={saving}>{t("Save")}</Button>
        </div>
      </form>
    </Modal>
  )
}

function ImportFromPlaylistModal({
  accounts,
  onClose,
  onImported,
}: {
  accounts: Account[]
  onClose: () => void
  onImported: (added: number, skipped: number, playlistName: string) => Promise<void>
}) {
  useTranslation()
  const [accountId, setAccountId] = useState(accounts[0]?.id ?? '')
  const [playlistId, setPlaylistId] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const ids = useMemo(() => (accountId ? [accountId] : []), [accountId])
  const { entries } = useProviderPlaylists(ids)
  const playlists = useMemo(
    () => entries[accountId]?.playlists ?? [],
    [entries, accountId],
  )

  useEffect(() => {
    if (playlists.length > 0 && !playlists.some((p) => p.id === playlistId)) {
      setPlaylistId(playlists[0].id)
    }
  }, [playlists, playlistId])

  async function submit(e: React.FormEvent) {
    e.preventDefault()
    if (!accountId || !playlistId) return
    setSubmitting(true)
    setError(null)
    try {
      const res = await api.importPlaylistToLibrary(accountId, playlistId)
      await onImported(res.added, res.skipped, res.playlist_name)
    } catch (err) {
      setError(errorMessage(err))
      setSubmitting(false)
    }
  }

  return (
    <Modal open onClose={onClose} title={t("Import from playlist")}>
      <form onSubmit={submit} className="flex flex-col gap-4">
        <SelectField
          label={t("Account")}
          value={accountId}
          onChange={(e) => { setAccountId(e.target.value); setPlaylistId('') }}
          options={accounts.map((a) => ({ value: a.id, label: a.name }))}
        />
        <SelectField
          label={t("Playlist")}
          value={playlistId}
          onChange={(e) => setPlaylistId(e.target.value)}
          disabled={playlists.length === 0}
          options={playlists.length > 0
            ? playlists.map((p) => ({ value: p.id, label: p.name }))
            : [{ value: '', label: entries[accountId]?.loading ? t("Loading…") : t("No playlists found") }]}
        />
        {error && <p role="alert" className="text-sm text-danger">{error}</p>}
        <div className="flex justify-end gap-2">
          <Button type="button" variant="secondary" onClick={onClose}>{t("Cancel")}</Button>
          <Button type="submit" loading={submitting} disabled={!accountId || !playlistId}>{t("Import")}</Button>
        </div>
      </form>
    </Modal>
  )
}

function ExportLibraryModal({
  accounts,
  selectedIds,
  totalCount,
  onClose,
  onExported,
}: {
  accounts: Account[]
  selectedIds: string[]
  totalCount: number
  onClose: () => void
  onExported: (jobId: string) => void
}) {
  useTranslation()
  const [accountId, setAccountId] = useState(accounts[0]?.id ?? '')
  const [mode, setMode] = useState<'create' | 'append'>('create')
  const [playlistId, setPlaylistId] = useState('')
  const [name, setName] = useState('SoundPush Library')
  const [description, setDescription] = useState('')
  const [isPublic, setIsPublic] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const ids = useMemo(() => (accountId ? [accountId] : []), [accountId])
  const { entries } = useProviderPlaylists(ids)
  const playlists = useMemo(
    () => (entries[accountId]?.playlists ?? []).filter((p) => p.owned !== false),
    [entries, accountId],
  )

  async function submit(e: React.FormEvent) {
    e.preventDefault()
    if (!accountId) return
    setSubmitting(true)
    setError(null)
    try {
      const job = await api.exportLibrary({
        destination_account: accountId,
        destination_mode: mode,
        destination_playlist_id: mode === 'append' ? playlistId : null,
        name: mode === 'create' ? name.trim() : undefined,
        description: mode === 'create' ? description : '',
        public: mode === 'create' ? isPublic : false,
        track_ids: selectedIds.length > 0 ? selectedIds : undefined,
      })
      onExported(job.id)
    } catch (err) {
      setError(errorMessage(err))
      setSubmitting(false)
    }
  }

  return (
    <Modal
      open
      onClose={onClose}
      title={t("Export to playlist")}
      description={selectedIds.length > 0
        ? t("Exporting {{count}} selected tracks.", { count: selectedIds.length })
        : t("Exporting all {{count}} saved tracks.", { count: totalCount })}
    >
      <form onSubmit={submit} className="flex flex-col gap-4">
        <SelectField
          label={t("Destination account")}
          value={accountId}
          onChange={(e) => { setAccountId(e.target.value); setPlaylistId('') }}
          options={accounts.map((a) => ({ value: a.id, label: a.name }))}
        />
        <SelectField
          label={t("Destination playlist")}
          value={mode}
          onChange={(e) => setMode(e.target.value as 'create' | 'append')}
          options={[
            { value: 'create', label: t("Create new") },
            { value: 'append', label: t("Existing playlist") },
          ]}
        />
        {mode === 'create' ? (
          <>
            <TextField label={t("Playlist name")} value={name} onChange={(e) => setName(e.target.value)} required />
            <TextField label={t("Description (optional)")} value={description} onChange={(e) => setDescription(e.target.value)} />
            <Toggle label={t("Make the new playlist public")} checked={isPublic} onChange={setIsPublic} />
          </>
        ) : (
          <SelectField
            label={t("Existing playlist")}
            value={playlistId}
            onChange={(e) => setPlaylistId(e.target.value)}
            options={playlists.map((p) => ({ value: p.id, label: p.name }))}
          />
        )}
        {error && <p role="alert" className="text-sm text-danger">{error}</p>}
        <div className="flex justify-end gap-2">
          <Button type="button" variant="secondary" onClick={onClose}>{t("Cancel")}</Button>
          <Button
            type="submit"
            loading={submitting}
            disabled={!accountId || (mode === 'append' && !playlistId) || (mode === 'create' && !name.trim())}
          >
            {t("Export")}
          </Button>
        </div>
      </form>
    </Modal>
  )
}
