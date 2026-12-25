import { t, useTranslation } from '@/i18n'
import { useState } from 'react'
import { LuTrash2 } from 'react-icons/lu'

import { api, ApiError, errorMessage } from '@/api'
import { capabilitiesOf } from '@/lib/accountCapabilities'
import { cn } from '@/lib/cn'
import { autoStartsOAuthRedirect, closeBlankPopup, preopenOAuthWindow } from '@/lib/connectPopup'
import { isSoundcloudBrowserPrimary } from '@/lib/soundcloudBrowser'
import { serviceLogoId, tagDot, tagText } from '@/lib/constants'
import type { Account, AuthKind } from '@/types'

import { Button } from '../ui/Button'
import { Card } from '../ui/Card'
import { ConfirmDialog } from '../ui/ConfirmDialog'
import { ServiceLogo } from '../ui/ServiceLogo'
import { Spinner } from '../ui/Spinner'
import { StatusPill } from '../ui/StatusPill'
import { TextField } from '../ui/TextField'
import { ConnectWizardModal } from './ConnectWizardModal'

const SERVICE_BLURBS: Record<string, string> = {
  get spotify() { return t("Syncs playlists through Spotify OAuth as either a source or destination.") },
  get tidal() { return t("Syncs playlists using an auto-renewing session from your signed-in TIDAL web player.") },
  get qobuz() { return t("Syncs playlists using the minimized API context from your signed-in Qobuz web player.") },
  get deezer() { return t("Syncs playlists using an auto-renewing session from your signed-in Deezer web player.") },
  get amazon() { return t("Syncs playlists using an auto-renewing session from your signed-in Amazon Music web player.") },
  get apple() { return t("Paste a couple of tokens from the Apple Music web player. No developer account needed.") },
  get ytmusic() { return t("Sign in with a Google account using a short code. Approve it from your phone or another tab.") },
  get yandex() { return t("Sign in with Yandex using a short code or paste your own Yandex Music OAuth token.") },
  get soundcloud() { return t("Sync your SoundCloud playlists with other services.") },
  get lastfm() { return t("Reads your listening history. Authorize it to read a private profile and love tracks.") },
  get listenbrainz() { return t("Read loved recordings and playlists by username; add a user token to receive them.") },
  get subsonic() { return t("Syncs playlists and starred songs already stored on your music server.") },
  get jellyfin() { return t("Syncs playlists with music already in your Jellyfin library and can push playlist cover art.") },
  get emby() { return t("Syncs playlists using music from your server library.") },
  get plex() { return t("Syncs playlists using music from your server library.") },
  get mopidy() { return t("Reads server playlists. Enable Mopidy’s M3U backend to write playlists.") },
  get lyrion() { return t("Reads server playlists. Set a playlist folder in Lyrion to write playlists.") },
  get qqmusic() { return t("Paste a QQ Music playlist link to use it as a source.") },
}

const AUTH_KIND_LABELS: Record<AuthKind, string> = {
  get oauth_redirect() { return t("Quick sign-in") },
  get oauth_device() { return t("Code from phone") },
  get token_paste() { return t("Browser session") },
  get api_key() { return t("API key") },
  get public_link() { return t("Public playlist link") },
}

/** Card border echoes severity: hairline for healthy, dashed for "nothing
 * here yet", solid danger only for errors. */
function borderClass(state: Account['state']): string {
  if (state === 'error') return 'border-danger'
  if (state === 'unconfigured') return 'border-dashed border-border-strong'
  return 'border-border'
}

export function AccountCard({ account, updating, onChanged }: {
  account: Account
  updating: boolean
  /** Awaited before the card leaves its pending state, so a disconnect cannot
   * keep rendering the stale "Connected" while the account list reloads. That
   * reload revalidates every provider live and takes seconds. */
  onChanged: () => void | Promise<void>
}) {
  useTranslation()
  const [wizardOpen, setWizardOpen] = useState(false)
  const [wizardPopup, setWizardPopup] = useState<Window | null>(null)
  const [confirmingDisconnect, setConfirmingDisconnect] = useState(false)
  const [confirmingRemove, setConfirmingRemove] = useState(false)
  const [disconnecting, setDisconnecting] = useState(false)
  const [editingLabel, setEditingLabel] = useState(false)
  const [label, setLabel] = useState(account.label)
  const [savingLabel, setSavingLabel] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const isConnected = account.state === 'connected' || account.state === 'expired'
  const needsReconnect = account.state === 'expired' || Boolean(account.needs_reauth)
  const activeConnection = account.connection && ['pending', 'awaiting_user', 'exchanging'].includes(account.connection.state)
    ? account.connection : null
  const capabilities = capabilitiesOf(account)
  const catalogOnly = capabilities.public_playlist_read && !capabilities.library_read
  const logoId = serviceLogoId(account.provider)
  const soundcloudBrowserPrimary = account.provider === 'soundcloud' && isSoundcloudBrowserPrimary(account)

  async function disconnect() {
    setDisconnecting(true)
    setError(null)
    try {
      await api.disconnectAccount(account.id)
      await onChanged()
      setConfirmingDisconnect(false)
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setDisconnecting(false)
    }
  }

  async function remove() {
    setDisconnecting(true)
    setError(null)
    try {
      await api.removeAccount(account.id)
      await onChanged()
      setConfirmingRemove(false)
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setDisconnecting(false)
    }
  }

  async function rename() {
    if (!label.trim()) return
    setSavingLabel(true)
    setError(null)
    try {
      await api.renameAccount(account.id, label.trim())
      await onChanged()
      setEditingLabel(false)
    } catch (err) {
      setError(err instanceof ApiError && err.status === 409 ? t("That profile name is already in use.") : errorMessage(err))
    } finally {
      setSavingLabel(false)
    }
  }

  function openWizard() {
    const autoStartsOAuth = !activeConnection && autoStartsOAuthRedirect(account)
    setWizardPopup(autoStartsOAuth ? preopenOAuthWindow(account.provider) : null)
    setWizardOpen(true)
  }

  function closeWizard() {
    closeBlankPopup(wizardPopup)
    setWizardOpen(false)
    setWizardPopup(null)
  }

  return (
    <Card data-tour="account-card" className={cn('flex flex-col gap-3.5 p-4 sm:p-5', borderClass(account.state))}>
      <div className="flex flex-wrap items-center gap-2.5">
        {logoId ? (
          <span
            className="grid size-11 shrink-0 place-items-center overflow-hidden rounded-card border border-border bg-surface-2"
            aria-hidden="true"
          >
            <ServiceLogo service={logoId} className={cn('size-6', tagText(account.provider))} />
          </span>
        ) : (
          <span className={cn('size-2.5 shrink-0 rounded-full', tagDot(account.provider))} aria-hidden="true" />
        )}
        <h3 className="text-base font-bold text-text">{account.name}</h3>
        <span className="font-mono text-[10px] tracking-wide text-text-3">{
          account.provider === 'listenbrainz' ? t("Username")
            : account.provider === 'subsonic' ? t("Password")
            : account.provider === 'mopidy' || account.provider === 'lyrion' ? t("Server URL")
            : account.playlist_browser?.active ? AUTH_KIND_LABELS.token_paste
            : soundcloudBrowserPrimary ? AUTH_KIND_LABELS.token_paste
            : AUTH_KIND_LABELS[account.auth_kind]
        }</span>
        {updating ? (
          <span role="status" className="ms-auto inline-flex items-center gap-1.5 text-xs text-text-2">
            <Spinner className="size-3 motion-reduce:animate-none" />
            {t("Updating account…")}
          </span>
        ) : <StatusPill state={account.state} className="ms-auto" />}
      </div>

      <p className="text-[13px] leading-relaxed text-text-2">{account.provider === 'anghami' && account.auth_kind === 'token_paste'
        ? t("Sync playlists through the signed-in Anghami web player.")
        : account.playlist_browser
        ? capabilities.library_write
          ? t("Sync playlists with your signed-in account or import a public playlist link.")
          : t("Read playlists from your signed-in account or use a public playlist link.")
        : account.auth_kind === 'public_link'
          ? t("Use public playlists as sources for sync and transfers. No developer key or sign-in is needed.")
          : SERVICE_BLURBS[account.provider] ?? ''}</p>

      {activeConnection && (
        <div role="status" className="flex flex-wrap items-center gap-2 rounded-control bg-info-soft px-3 py-2 text-xs leading-relaxed text-text-2">
          <Spinner className="size-3.5 shrink-0" />
          <span>{t("Connection awaiting confirmation")}</span>
          {activeConnection.user_code && (
            <code className="rounded bg-surface-2 px-1.5 py-0.5 font-mono text-[12px] font-semibold text-text" dir="ltr">
              {activeConnection.user_code}
            </code>
          )}
          <Button size="sm" variant="secondary" className="ms-auto" disabled={updating} onClick={openWizard}>
            {t("Resume")}
          </Button>
        </div>
      )}

      {account.needs_reauth && (
        <p role="status" className="rounded-control bg-warning-soft px-3.5 py-2.5 text-[12.5px] leading-relaxed text-warning">
          {t("Your session has expired. Reconnect to continue syncing this account.")}
        </p>
      )}

      {editingLabel && (
        <div className="flex items-end gap-2">
          <TextField label={t("Profile label")} value={label} onChange={(event) => setLabel(event.target.value)} />
          <Button size="sm" loading={savingLabel} disabled={!label.trim()} onClick={() => void rename()}>
            {t("Save")}
          </Button>
          <Button variant="ghost" size="sm" onClick={() => { setLabel(account.label); setEditingLabel(false) }}>
            {t("Cancel")}
          </Button>
        </div>
      )}

      {catalogOnly && account.detail && (
        <p className="rounded-control bg-info-soft px-3.5 py-2.5 text-[12.5px] leading-relaxed text-text-2">
          {account.detail}
        </p>
      )}

      {account.detail && account.state !== 'connected' && account.state !== 'error'
        && !(soundcloudBrowserPrimary && account.error_code === 'config_missing') && (
        <p className="text-xs leading-relaxed text-text-3">{account.detail}</p>
      )}

      {account.state === 'error' && account.detail && (
        <div className="flex gap-2.5 rounded-control bg-danger-soft px-3.5 py-2.5">
          <span className="font-mono text-xs font-semibold text-danger" aria-hidden="true">
            !
          </span>
          <p className="text-[12.5px] leading-relaxed text-text-2">{account.detail}</p>
        </div>
      )}

      {error && !confirmingRemove && <p role="alert" className="text-xs text-danger">{error}</p>}

      <div className="mt-auto flex flex-wrap items-center gap-2 border-t border-border pt-3">
        <Button variant={isConnected ? "secondary" : "primary"} size="sm" disabled={updating} onClick={openWizard}>
          {needsReconnect || isConnected ? t("Reconnect") : t("Connect")}
        </Button>
        {isConnected && (
          <Button variant="ghost" size="sm" onClick={() => setConfirmingDisconnect(true)}>
            {t("Disconnect")}
          </Button>
        )}
        {!editingLabel && (
          <Button variant="ghost" size="sm" onClick={() => setEditingLabel(true)}>
            {t("Rename")}
          </Button>
        )}
        <Button className="ms-auto" variant="ghost" size="sm" icon={<LuTrash2 className="size-3.5" aria-hidden="true" />}
          onClick={() => { setError(null); setConfirmingRemove(true) }}>
          {t("Remove")}
        </Button>
      </div>

      <ConnectWizardModal
        account={account}
        open={wizardOpen}
        preopenedWindow={wizardPopup}
        onClose={closeWizard}
        onConnected={() => {
          closeWizard()
          onChanged()
        }}
        onChanged={onChanged}
      />

      <ConfirmDialog
        open={confirmingDisconnect}
        title={t("Disconnect {{accountName}}?", { accountName: account.name })}
        description={t("You can reconnect at any time. Existing playlists on this service won't be deleted.")}
        confirmLabel={t("Disconnect")}
        danger
        loading={disconnecting}
        onConfirm={() => void disconnect()}
        onCancel={() => setConfirmingDisconnect(false)}
      />

      <ConfirmDialog
        open={confirmingRemove}
        title={t("Remove {{accountName}}?", { accountName: account.name })}
        description={t("This removes the account from SoundPush and clears its saved sign-in. Syncs can continue if their remaining accounts support them.")}
        confirmLabel={t("Remove profile")}
        danger
        loading={disconnecting}
        error={error}
        onConfirm={() => void remove()}
        onCancel={() => setConfirmingRemove(false)}
      />
    </Card>
  )
}
