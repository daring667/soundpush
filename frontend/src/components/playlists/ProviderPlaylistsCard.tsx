import { t, useTranslation } from '@/i18n'
import { Fragment, useMemo } from 'react'
import { Link } from 'react-router-dom'
import useSWR from 'swr'
import { LuExternalLink, LuHeart, LuListMusic } from 'react-icons/lu'

import { api, errorMessage } from '@/api'
import type { ProviderPlaylistsEntry } from '@/hooks/useProviderPlaylists'
import { capabilitiesOf } from '@/lib/accountCapabilities'
import { cn } from '@/lib/cn'
import { serviceHomeUrl, serviceLogoId, tagText } from '@/lib/constants'
import { formatTrackCount } from '@/lib/format'
import { nativeLikedTracksName } from '@/lib/likedTracks'
import { playlistLibraryLabel, playlistLibraryRank } from '@/lib/playlistLibrary'
import type { Account, ProviderPlaylist } from '@/types'

import { PlaylistExportActions } from './PlaylistExportActions'
import { Button } from '../ui/Button'
import { Card } from '../ui/Card'
import { CoverArt } from '../ui/CoverArt'
import { EmptyState } from '../ui/EmptyState'
import { LoadingStatus, Skeleton } from '../ui/Skeleton'
import { ServiceLogo } from '../ui/ServiceLogo'
import { BUTTON_BASE_CLASSES, BUTTON_SIZE_CLASSES, BUTTON_VARIANT_CLASSES } from '../ui/buttonStyles'

export type PlaylistSort = 'service' | 'name-asc' | 'name-desc'
export type PlaylistLayout = 'grid' | 'rows'

/** One provider's playlists for the Browse section. Handles all four states
 * explicitly: not connected, loading, errored, and loaded (possibly empty). */
export function ProviderPlaylistsCard({
  account,
  entry,
  sort,
  layout,
  onOpenPlaylist,
  onRetry,
}: {
  account: Account
  entry: ProviderPlaylistsEntry | undefined
  sort: PlaylistSort
  layout: PlaylistLayout
  onOpenPlaylist: (playlist: ProviderPlaylist) => void
  onRetry: () => void
}) {
  const { i18n } = useTranslation()
  const connected = account.state === 'connected'
  const libraryReadable = capabilitiesOf(account).library_read
  const canBrowseLikedTracks = connected && libraryReadable && account.provider === 'yandex'
  const {
    data: likedTracks,
    error: likedTracksError,
    isLoading: likedTracksLoading,
    mutate: refreshLikedTracks,
  } = useSWR(
    canBrowseLikedTracks ? ['liked-tracks-summary', account.id] : null,
    () => api.getLikedTracksSummary(account.id),
    { revalidateOnFocus: false, dedupingInterval: 2_000 },
  )
  const logoId = serviceLogoId(account.provider)
  const homeUrl = serviceHomeUrl(account.provider)
  const playlists = useMemo(() => {
    const source = entry?.playlists ?? []
    const collator = new Intl.Collator(i18n.resolvedLanguage, { numeric: true, sensitivity: 'base' })
    return [...source].sort((left, right) => playlistLibraryRank(left) - playlistLibraryRank(right) ||
      (sort === 'service' ? 0 : (sort === 'name-desc' ? -1 : 1) * collator.compare(left.name, right.name)))
  }, [entry?.playlists, sort, i18n.resolvedLanguage])
  const likedTracksPlaylist: ProviderPlaylist | null = canBrowseLikedTracks
    ? {
      id: likedTracks?.id ?? 'liked-tracks',
      name: nativeLikedTracksName(account.provider),
      count: likedTracks?.count ?? null,
      image: '',
      external_url: '',
      collection_kind: 'liked_tracks',
    }
    : null
  const showRegularPlaylists = Boolean(entry?.playlists.length)
  const showLikedTracks = Boolean(likedTracksPlaylist && !likedTracksError)

  return (
    <Card role="region" aria-label={account.name} className="flex flex-col gap-3 p-4 sm:p-5">
      <div data-tour="playlist-browser" className={cn('flex w-full', layout === 'grid' ? 'flex-col items-start gap-1.5' : 'flex-wrap items-center justify-between gap-3')}>
        <div className={cn('flex min-w-0 items-center gap-2', layout === 'grid' ? 'w-full' : 'flex-1 basis-60')}>
          {logoId && <ServiceLogo service={logoId} className={cn('size-4 shrink-0', tagText(account.provider))} />}
          <h3 title={account.name} className={cn('min-w-0 flex-1 text-base font-bold text-text', layout === 'grid' ? 'truncate' : 'break-words')}>{account.name}</h3>
          {connected && entry && entry.playlists.length > 0 && (
            <span className="shrink-0 font-mono text-[11px] text-text-3">
              {t("{{count, number}} playlist", { count: entry.playlists.length, defaultValue_one: "{{count, number}} playlist", defaultValue_other: "{{count, number}} playlists" })}
            </span>
          )}
        </div>
        {connected && homeUrl ? (
          <a
            href={homeUrl}
            target="_blank"
            rel="noreferrer"
            className={cn('inline-flex min-h-8 items-center gap-1.5 rounded-control px-2 text-[11.5px] font-semibold text-text-3 hover:bg-surface-2 hover:text-text-2', layout === 'grid' && 'self-end')}
          >
            {t("Open service")}
            <LuExternalLink className="size-3" aria-hidden="true" />
          </a>
        ) : null}
      </div>

      {entry?.error && entry.playlists.length > 0 && (
        <p className="rounded-control bg-warning-soft px-3 py-2 text-xs text-text-2">
          {t("Showing the saved list. Refresh failed: {{entryError}}", { entryError: entry.error })}
        </p>
      )}

      {!connected ? (
        <EmptyState
          className="py-6"
          title={t("Nothing to browse yet.")}
          description={t("Connect this service and its playlists appear here, ready for pairing.")}
          action={
            <Link to="/accounts" className={cn(BUTTON_BASE_CLASSES, BUTTON_SIZE_CLASSES.sm, BUTTON_VARIANT_CLASSES.primary)}>
              {t("Connect")}
            </Link>
          }
        />
      ) : !libraryReadable ? (
        <EmptyState
          className="py-6"
          title={t("Catalog access only")}
          description={account.detail || t("Paste a public playlist link on Transfers. Library browsing and writes are unavailable.")}
        />
      ) : !entry || (entry.loading && entry.playlists.length === 0) ? (
        <LoadingStatus label={t("Loading {{accountName}} playlists…", { accountName: account.name })}>
          <div className="flex flex-col gap-2">
            <Skeleton className="h-9 w-full" />
            <Skeleton className="h-9 w-full" />
            <Skeleton className="h-9 w-full" />
          </div>
        </LoadingStatus>
      ) : entry.error && entry.playlists.length === 0 ? (
        <div className="flex flex-col items-start gap-3 rounded-control bg-danger-soft p-3">
          <p className="text-sm text-danger">{t("Could not load playlists: {{entryError}}", { entryError: entry.error })}</p>
          <Button variant="secondary" size="sm" onClick={onRetry}>{t("Retry")}</Button>
        </div>
      ) : showRegularPlaylists || showLikedTracks || (likedTracksLoading && canBrowseLikedTracks) ? (
        <ul className="thin-scrollbar flex max-h-80 flex-col divide-y divide-border overflow-y-auto">
          {playlists.map((p, i) => (
            <Fragment key={p.id}>
              {p.library_kind && p.library_kind !== playlists[i - 1]?.library_kind && (
                <li className="py-2 text-xs font-semibold text-text-2">{playlistLibraryLabel(p.library_kind)}</li>
              )}
              <li className="flex items-center gap-3 py-2">
                <button
                  type="button"
                  onClick={() => onOpenPlaylist(p)}
                  className="group flex min-w-0 flex-1 items-center gap-3 rounded-control text-start hover:text-accent"
                  aria-label={t("Open {{pName}} inside SoundPush", { pName: p.name })}
                >
                  <span className="shrink-0 font-mono text-[10px] text-text-3" aria-hidden="true">
                    {String(i + 1).padStart(2, '0')}
                  </span>
                  <CoverArt image={p.image} />
                  <span className="min-w-0 flex-1">
                    <span title={p.name} className={cn('block text-[13.5px] font-medium text-text group-hover:text-accent', layout === 'grid' ? 'truncate' : 'break-words')}>{p.name}</span>
                    {formatTrackCount(p.count) ? (
                      <span className="block font-mono text-[11.5px] text-text-3">{formatTrackCount(p.count)}</span>
                    ) : null}
                  </span>
                  <LuListMusic className="size-3.5 shrink-0 text-text-3 group-hover:text-accent" aria-hidden="true" />
                </button>
                {p.external_url ? (
                  <a
                    href={p.external_url}
                    target="_blank"
                    rel="noreferrer"
                    aria-label={t("Open {{pName}} in {{accountName}}", { pName: p.name, accountName: account.name })}
                    title={t("Open in {{accountName}}", { accountName: account.name })}
                    className="inline-flex size-11 shrink-0 items-center justify-center rounded-control text-text-3 hover:bg-surface-2 hover:text-text md:size-8"
                  >
                    <LuExternalLink className="size-3.5" aria-hidden="true" />
                  </a>
                ) : null}
              </li>
            </Fragment>
          ))}
          {canBrowseLikedTracks && likedTracksPlaylist && !likedTracksError && (
            <li className="flex items-center gap-3 py-2">
              <span className="shrink-0 font-mono text-[10px] text-text-3" aria-hidden="true">
                {String(playlists.length + 1).padStart(2, '0')}
              </span>
              <button
                type="button"
                onClick={() => onOpenPlaylist(likedTracksPlaylist)}
                disabled={!likedTracks}
                className="group flex min-w-0 flex-1 items-center gap-3 rounded-control text-start hover:text-accent disabled:cursor-wait"
                aria-label={t("Open {{pName}} inside SoundPush", { pName: likedTracksPlaylist.name })}
              >
                <CoverArt image="" collectionKind="liked_tracks" />
                <span className="min-w-0 flex-1">
                  <span className={cn('block text-[13.5px] font-medium text-text group-hover:text-accent', layout === 'grid' ? 'truncate' : 'break-words')}>
                    {likedTracksPlaylist.name}
                  </span>
                  {likedTracksLoading && !likedTracks ? (
                    <span className="block font-mono text-[11.5px] text-text-3">{t("Loading…")}</span>
                  ) : formatTrackCount(likedTracksPlaylist.count) ? (
                    <span className="block font-mono text-[11.5px] text-text-3">{formatTrackCount(likedTracksPlaylist.count)}</span>
                  ) : null}
                </span>
                <LuHeart className="size-3.5 shrink-0 fill-current text-rose-400 group-hover:text-accent" aria-hidden="true" />
              </button>
            </li>
          )}
        </ul>
      ) : (
        <EmptyState
          className="py-6"
          title={t("No playlists found")}
          description={t("No playlists were returned. Refresh once before creating a new one.")}
          action={<Button variant="secondary" size="sm" onClick={onRetry}>{t("Refresh")}</Button>}
        />
      )}
      {canBrowseLikedTracks && likedTracksError && (
        <div className="flex flex-col items-start gap-2 rounded-control bg-warning-soft px-3 py-2.5">
          <p role="alert" className="text-xs text-text-2">
            {nativeLikedTracksName(account.provider)}: {errorMessage(likedTracksError)}
          </p>
          <Button variant="secondary" size="sm" onClick={() => void refreshLikedTracks()}>{t("Retry")}</Button>
        </div>
      )}

      {connected && libraryReadable && account.transferable && entry && entry.playlists.length > 0 ? (
        <div className="border-t border-border pt-3">
          <p className="font-mono text-[9px] font-bold uppercase tracking-[0.12em] text-text-3">
            {t("Local backup")}
          </p>
          <p className="mt-1 text-xs leading-relaxed text-text-3">
            {t("Export every playlist with its ordered track metadata.")}
          </p>
          <PlaylistExportActions
            provider={account.id}
            providerName={account.name}
            className="mt-2"
          />
        </div>
      ) : null}
    </Card>
  )
}
