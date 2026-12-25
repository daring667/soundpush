import { t, useTranslation } from '@/i18n'
import { Fragment, useEffect, useState } from 'react'
import { LuPlus } from 'react-icons/lu'

import { api, errorMessage } from '@/api'
import { AccountCard } from '@/components/accounts/AccountCard'
import { ConnectWizardModal } from '@/components/accounts/ConnectWizardModal'
import { FeatureGuide } from '@/components/onboarding/FeatureGuide'
import { Card } from '@/components/ui/Card'
import { EmptyState } from '@/components/ui/EmptyState'
import { FilterSelect } from '@/components/ui/FilterSelect'
import { ServiceLogo } from '@/components/ui/ServiceLogo'
import type { ServiceId } from '@/components/ui/ServiceLogo'
import { LoadingStatus, Skeleton } from '@/components/ui/Skeleton'
import { useAccounts } from '@/hooks/useAccounts'
import { useFeature } from '@/hooks/useAppEnvironment'
import { useOwnerSignIn } from '@/hooks/useOwnerSignIn'
import { useSyncStatus } from '@/hooks/useSyncStatus'
import { isListedAccount, needsSoundCloudVerification } from '@/lib/accountCapabilities'
import { autoStartsOAuthRedirect, closeBlankPopup, preopenOAuthWindow } from '@/lib/connectPopup'
import type { Account } from '@/types'

const ALL_PROVIDERS = [
  ['spotify', 'Spotify'], ['tidal', 'TIDAL'], ['qobuz', 'Qobuz'], ['deezer', 'Deezer'],
  ['amazon', 'Amazon Music'], ['apple', 'Apple Music'], ['ytmusic', 'YouTube Music'],
  ['yandex', 'Яндекс Музыка'],
  ['soundcloud', 'SoundCloud'], ['lastfm', 'Last.fm'], ['listenbrainz', 'ListenBrainz'],
  ['subsonic', 'Navidrome / Subsonic'], ['jellyfin', 'Jellyfin'],
  ['emby', 'Emby'], ['plex', 'Plex'], ['mopidy', 'Mopidy'], ['lyrion', 'Lyrion Music Server'],
  ['anghami', 'Anghami'], ['qqmusic', 'QQ Music'],
  ['audiomack', 'Audiomack'], ['gaana', 'Gaana'], ['jiosaavn', 'JioSaavn'],
  ['linemusic', 'LINE MUSIC'], ['netease', 'NetEase Cloud Music'], ['pandora', 'Pandora'], ['vibe', 'Naver Vibe'],
] as const
/** The hosted multi-user product only offers these services. */
const MULTIUSER_PROVIDERS = [
  ['spotify', 'Spotify'],
  ['yandex', 'Яндекс Музыка'],
  ['ytmusic', 'YouTube Music'],
  ['soundcloud', 'SoundCloud'],
] as const

export default function Accounts() {
  useTranslation()
  const { multiuser } = useOwnerSignIn()
  const providers = multiuser ? MULTIUSER_PROVIDERS : ALL_PROVIDERS
  const providerIds = new Set<string>(providers.map(([id]) => id))
  const { accounts, loading, error, refresh } = useAccounts()
  const syncEnabled = useFeature('sync')
  const { status } = useSyncStatus(syncEnabled)
  const [adding, setAdding] = useState(false)
  const [setup, setSetup] = useState<Account | null>(null)
  const [setupPopup, setSetupPopup] = useState<Window | null>(null)
  const [addError, setAddError] = useState<string | null>(null)
  const [updating, setUpdating] = useState<string[]>([])
  const [nowMs, setNowMs] = useState(() => Date.now())
  const activeConnections = (accounts ?? []).filter(
    (account) => account.connection && ['pending', 'awaiting_user', 'exchanging'].includes(account.connection.state),
  )

  // Live account_connection events + a short fallback poll while any handshake
  // is active. Refreshing on visibilitychange resumes a handshake after the
  // phone returns from the system browser tab.
  useEffect(() => {
    let debounce: number | undefined
    const triggerRefresh = () => {
      if (debounce !== undefined) window.clearTimeout(debounce)
      debounce = window.setTimeout(() => void refresh(), 250)
    }
    const source = new EventSource('/events')
    source.onmessage = (event: MessageEvent<string>) => {
      try {
        const parsed = JSON.parse(event.data) as { kind?: string }
        if (parsed.kind === 'account_connection') triggerRefresh()
      } catch {
        // Ignore malformed keep-alive/other event payloads.
      }
    }
    const onVisibility = () => {
      if (document.visibilityState === 'visible') triggerRefresh()
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      source.close()
      document.removeEventListener('visibilitychange', onVisibility)
      if (debounce !== undefined) window.clearTimeout(debounce)
    }
  }, [refresh])

  const hasActiveConnection = activeConnections.length > 0
  useEffect(() => {
    if (!hasActiveConnection) return
    const poll = window.setInterval(() => { void refresh() }, 3000)
    const tick = window.setInterval(() => setNowMs(Date.now()), 1000)
    return () => {
      window.clearInterval(poll)
      window.clearInterval(tick)
    }
  }, [hasActiveConnection, refresh])
  const recentPasses = [status?.last, ...(status?.jobs ?? []).map((job) => job.last)]
    .filter((pass) => pass != null)
    .sort((a, b) => (b.started_at ?? 0) - (a.started_at ?? 0))
  const shownAccounts = (accounts?.filter((a) => (!multiuser || providerIds.has(a.provider)) && isListedAccount(a)) ?? []).map((account): Account => {
    if (account.provider !== 'soundcloud' || !account.browser_mode || account.state !== 'connected') return account
    for (const pass of recentPasses) {
      const target = pass.per_target?.find((entry) => entry.name === account.name)
      if (!target) continue
      const refreshed = pass.started_at !== undefined && (account.browser_session_updated_at ?? 0) > pass.started_at
      const challenge = [target.error, ...(target.failures ?? []).map((failure) => failure.error)]
        .find(needsSoundCloudVerification)
      if (!refreshed && challenge) {
        return { ...account, state: 'expired', detail: challenge }
      }
      break
    }
    return account.browser_verification_warning
      ? { ...account, state: 'expired', detail: account.browser_verification_warning }
      : account
  })
  const reconnect = shownAccounts.filter(({ state }) => state === 'expired' || state === 'error')
  const unconfigured = shownAccounts.filter(({ state }) => state === 'unconfigured')
  const connected = shownAccounts.filter(({ state }) => state === 'connected')
  const attentionCount = reconnect.length + unconfigured.length

  async function refreshAccount(id: string) {
    setUpdating(ids => [...ids, id])
    try {
      await refresh()
    } finally {
      setUpdating(ids => {
        const completed = ids.indexOf(id)
        return ids.filter((_, index) => index !== completed)
      })
    }
  }

  async function addProfile(provider: ServiceId | '') {
    if (!provider || adding) return
    // Redirect providers open their sign-in page in a pre-opened tab from
    // inside this click so popup blockers allow it, then the wizard navigates it.
    const popup = preopenOAuthWindow(provider)
    setAdding(true)
    setAddError(null)
    try {
      const account = await api.addAccount(provider, '')
      const keepPopup = popup && autoStartsOAuthRedirect(account) ? popup : null
      if (popup && !keepPopup) closeBlankPopup(popup)
      setSetup(account)
      setSetupPopup(keepPopup)
      void refresh()
    } catch (err) {
      closeBlankPopup(popup)
      setAddError(errorMessage(err))
    } finally {
      setAdding(false)
    }
  }

  return (
    <div className="flex flex-col gap-6">
      <div className="flex flex-col gap-1">
        <h1 className="text-xl font-bold tracking-tight text-text sm:text-[22px]">{t("Accounts")}</h1>
        <p className="text-[13.5px] text-text-3">
          {t("Credentials never leave this machine. They're stored in SoundPush's own data folder.")}
        </p>
      </div>

      <FeatureGuide page="accounts" />

      <Card data-tour="account-add" className="p-4">
        <FilterSelect<ServiceId | ''>
          variant="field"
          className="w-full sm:max-w-sm"
          ariaLabel={t("Add account")}
          caption={t("Add account")}
          placeholder={adding ? t("Opening…") : t("Choose a service…")}
          searchable
          busy={adding}
          value=""
          onChange={(provider) => void addProfile(provider)}
          icon={<LuPlus className="size-4" />}
          options={providers.map(([value, name]) => ({
            value, label: name,
            leading: <ServiceLogo service={value} className="size-4" />,
          }))}
        />
      </Card>
      {addError && <p role="alert" className="rounded-control bg-danger-soft px-3 py-2 text-sm text-danger">{t("Could not add profile: {{addError}}", { addError: addError })}</p>}

      {activeConnections.length > 0 && (
        <div role="status" className="flex flex-col gap-1.5 rounded-control border border-border bg-info-soft px-3.5 py-3 text-sm text-text-2">
          <p className="font-medium text-text">{t("Connection awaiting confirmation")}</p>
          {activeConnections.map((account) => {
            const connection = account.connection
            if (!connection) return null
            const remaining = connection.expires_at
              ? Math.max(0, Math.ceil(connection.expires_at - nowMs / 1000))
              : (connection.remaining_seconds ?? 0)
            const minutes = Math.floor(remaining / 60)
            const seconds = String(remaining % 60).padStart(2, '0')
            return (
              <p key={account.id} className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
                <span className="font-medium text-text">{account.name}</span>
                {connection.user_code && (
                  <code className="rounded bg-surface-2 px-1.5 py-0.5 font-mono text-[12px] font-semibold text-text" dir="ltr">
                    {connection.user_code}
                  </code>
                )}
                <span className="text-text-3">{t("Open the account card to resume or cancel. Expires in {{time}}", { time: `${minutes}:${seconds}` })}</span>
              </p>
            )
          })}
        </div>
      )}

      {error && <p className="rounded-control bg-danger-soft px-3 py-2 text-sm text-danger">{t("Could not load accounts: {{error}}", { error: error })}</p>}

      {loading && !accounts ? (
        <LoadingStatus label={t("Loading accounts…")}>
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            {[0, 1, 2, 3].map((i) => (
              <Skeleton key={i} className="h-40 w-full rounded-card" />
            ))}
          </div>
        </LoadingStatus>
      ) : shownAccounts.length > 0 ? (
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          {attentionCount > 0 && (
            <h2 className="col-span-full text-base font-bold text-text">{t('Needs attention')}</h2>
          )}
          {[...reconnect, ...unconfigured, ...connected].map((account, index) => (
            <Fragment key={account.id}>
              {index === attentionCount && (
                <h2 className="col-span-full text-base font-bold text-text">{t("Connected accounts")}</h2>
              )}
              <AccountCard account={account} updating={updating.includes(account.id)}
                onChanged={() => refreshAccount(account.id)} />
            </Fragment>
          ))}
        </div>
      ) : accounts ? <EmptyState title={t("No accounts added")} /> : null}
      {setup && (
        <ConnectWizardModal
          account={setup}
          open
          preopenedWindow={setupPopup}
          onClose={() => { setSetup(null); setSetupPopup(null) }}
          onConnected={() => { setSetup(null); setSetupPopup(null); void refreshAccount(setup.id) }}
          onChanged={() => void refreshAccount(setup.id)}
        />
      )}
    </div>
  )
}
