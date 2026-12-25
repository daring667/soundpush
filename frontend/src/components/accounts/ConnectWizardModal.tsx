import { i18n, t, Trans, useTranslation } from '@/i18n'
import { useEffect, useMemo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { LuCheck, LuChevronDown, LuCircleAlert, LuCircleHelp, LuClipboardPaste, LuExternalLink, LuInfinity } from 'react-icons/lu'

import { api, ApiError, errorMessage } from '@/api'
import { autoStartsOAuthRedirect, closeBlankPopup } from '@/lib/connectPopup'
import { hasHeaderPasteFields, parseHeaderPaste } from '@/lib/headerPaste'
import { linkify } from '@/lib/linkify'
import { detectSpotifyGuideBrowser, isHandheldDevice } from '@/lib/spotifyConnect'
import type { SpotifyGuideBrowser } from '@/lib/spotifyConnect'
import { canSwitchSoundcloudToOAuth, isSoundcloudBrowserPrimary, soundcloudBrowserErrorKind } from '@/lib/soundcloudBrowser'
import type { Account, AccountField, AccountState, ConnectionAttempt, ConnectionAttemptState, PollResponse } from '@/types'

import { Button } from '../ui/Button'
import { CopyButton } from '../ui/CopyButton'
import { LinkButton } from '../ui/LinkButton'
import { Modal } from '../ui/Modal'
import { Spinner } from '../ui/Spinner'
import { TextField } from '../ui/TextField'

interface Props {
  account: Account
  open: boolean
  /** Blank tab opened synchronously on the Connect click for redirect flows
   * (SoundCloud), navigated as soon as the backend returns the authorize URL. */
  preopenedWindow?: Window | null
  onClose: () => void
  /** Fired after a brief confirmation once the account reaches
   * `state: "connected"`. The parent decides what that means (AccountCard
   * closes the wizard and refreshes the list). */
  onConnected: () => void
  /** Fired after any other change that should refresh the account list, but
   * shouldn't close the wizard or show the big "Connected!" confirmation —
   * currently just YouTube Music's no-quota mode toggle, which is a smaller
   * in-place setting on an already-configured account. */
  onChanged: () => void
}

interface DirectResult {
  state: AccountState
  detail: string | null
}

/** Exact `detail` string the backend sets on the ytmusic account while
 * no-quota (browser cookies) mode is active — the same value GET
 * /api/accounts reports, so this doubles as both the "is it on" check and
 * the success copy. */
const YTMUSIC_BROWSER_MODE_DETAIL = 'no-quota (browser cookies) mode'

const AUTH_KIND_TITLES: Record<Account['auth_kind'], string> = {
  get oauth_redirect() { return t("Connect with a browser sign-in") },
  get oauth_device() { return t("Connect with a device code") },
  get token_paste() { return t("Connect from a signed-in browser session") },
  get api_key() { return t("Connect with a server URL and API key") },
  get public_link() { return t("Connect with a public playlist link") },
}

/** Inline monospace token for header names / literal values inside the guides. */
function Code({ children }: { children: ReactNode }) {
  return <code className="rounded bg-inset px-1 py-0.5 font-mono text-[12px] text-text">{children}</code>
}

/** Inline hyperlink for a guide step's own reference (e.g. "open
 * music.apple.com") — new tab, styled like the guide's standalone CTA link. */
function GuideLink({ href, children }: { href: string; children?: ReactNode }) {
  return (
    <a href={href} target="_blank" rel="noopener noreferrer" className="text-accent hover:underline">
      {children}
    </a>
  )
}

interface ConnectGuideContent {
  title?: string
  intro: string
  steps: ReactNode[]
  note?: string
  link?: { href: string; label: string }
}

function ServerAddressStep({ port }: { port: number }) {
  return <Trans i18nKey={"Enter your <strong1>Server URL</strong1>. On the same machine, use <code2/>. If SoundPush runs in Docker and the server runs on the host, use <code3/>."} components={{
    strong1: <strong />,
    code2: <Code>{`http://localhost:${port}`}</Code>,
    code3: <Code>{`http://host.docker.internal:${port}`}</Code>,
  }} />
}

// Per-provider "how do I actually get these values" walkthroughs, shown as a
// collapsed disclosure above the credential fields. Keep in sync with the
// concise per-field `help` hints defined on each connector (services/accounts).
function connectGuides(): Record<string, ConnectGuideContent> { return {
  spotify: {
    intro: t("Spotify uses a shared Spotify OAuth app configured once by the SoundPush administrator."),
    steps: [
      t("Click Connect, then continue to sign in on Spotify in the new tab."),
      t("After approving access, SoundPush checks that your library is readable and marks the account connected."),
      t("If the service asks for a browser verification, complete it in Spotify and try again."),
    ],
    note: t("If the service reports that it isn't configured, ask the administrator to set the server's Spotify client ID and secret."),
    link: { href: 'https://open.spotify.com', label: t("Open Spotify web player") },
  },
  tidal: {
    intro: t("Import the renewable session already issued to your signed-in TIDAL web player—no developer app is needed."),
    steps: [
      <>
        <Trans i18nKey={"Open <link1/>, open dev tools (<code2/>) → <strong3>Network</strong3>, and enable <strong4>Preserve log</strong4>."} components={{ link1: <GuideLink href="https://listen.tidal.com">listen.tidal.com</GuideLink>, code2: <Code>F12</Code>, strong3: <strong />, strong4: <strong /> }} />
      </>,
      <>
        <Trans i18nKey={"Sign out of TIDAL and sign back in, then filter the Network list for <code1/>."} components={{ code1: <Code>oauth2/token</Code> }} />
      </>,
      <>
        <Trans i18nKey={"Select the successful <code1/> request. Open <strong2>Payload</strong2> (Chrome/Edge) or <strong3>Request</strong3> (Firefox), then copy its <code4/> form value."} components={{ code1: <Code>auth.tidal.com/v1/oauth2/token</Code>, strong2: <strong />, strong3: <strong />, code4: <Code>client_id</Code> }} />
      </>,
      <>
        <Trans i18nKey={"Open <strong1>Response</strong1>, then copy the complete JSON into the token-response field. It should contain both <code2/> and <code3/>."} components={{ strong1: <strong />, code2: <Code>access_token</Code>, code3: <Code>refresh_token</Code> }} />
      </>,
    ],
    note: t("Treat the response like a password. The request client_id is public metadata; it is not the numeric cid inside the access token. SoundPush proves renewal before reporting success, discards profile data, and automatically persists token rotation. Older OpenAPI request-header pastes still work but cannot renew."),
    link: { href: 'https://listen.tidal.com', label: t("Open TIDAL web player") },
  },
  qobuz: {
    intro: t("Use the first-party API session from your signed-in Qobuz web player; no business API approval is needed."),
    steps: [
      <>
        <Trans i18nKey={"Open <link1/>, sign in, and open dev tools (<code2/>) → <strong3>Network</strong3>."} components={{ link1: <GuideLink href="https://play.qobuz.com">play.qobuz.com</GuideLink>, code2: <Code>F12</Code>, strong3: <strong /> }} />
      </>,
      <><Trans i18nKey={"Play or browse anything, then filter for <code1/>."} components={{ code1: <Code>api.json/0.2</Code> }} /></>,
      <>
        <Trans i18nKey={"Choose any request that contains <code1/> and <code2/>, then copy its <strong3>request headers</strong3> or choose <strong4>Copy as cURL</strong4>."} components={{ code1: <Code>X-App-Id</Code>, code2: <Code>X-User-Auth-Token</Code>, strong3: <strong />, strong4: <strong /> }} />
      </>,
      <>{t("Paste it below; SoundPush keeps only those two Qobuz authentication headers.")}</>,
    ],
    note: t("An album/story request works when its signed-in X-App-Id and X-User-Auth-Token headers are included. Cookies are discarded."),
  },
  deezer: {
    intro: t("Use Deezer’s signed-in renewal session to keep its short-lived Pipe token current automatically."),
    steps: [
      <>
        <Trans i18nKey={"Open <link1/>, sign in, and open dev tools (<code2/>) → <strong3>Network</strong3>."} components={{ link1: <GuideLink href="https://www.deezer.com">deezer.com</GuideLink>, code2: <Code>F12</Code>, strong3: <strong /> }} />
      </>,
      <><Trans i18nKey={"Reload Deezer, then filter for <code1/>."} components={{ code1: <Code>auth.deezer.com/login/renew</Code> }} /></>,
      <>
        <Trans i18nKey={"Select the renewal <code1/> and choose <strong2>Copy → Copy request headers</strong2> (or <strong3>Copy as cURL</strong3>), then paste it into the renewal field below."} components={{ code1: <Code>POST</Code>, strong2: <strong />, strong3: <strong /> }} />
      </>,
      <>
        <Trans i18nKey={"SoundPush keeps only the <code1/> cookie. A current <code2/> Bearer request is an optional immediate bootstrap."} components={{ code1: <Code>refresh-token</Code>, code2: <Code>pipe.deezer.com/api</Code> }} />
      </>,
      <>
        <Trans i18nKey={"Firefox may copy only a semicolon-delimited cookie block; paste that whole block into the renewal field and SoundPush will still extract only <code1/>."} components={{ code1: <Code>refresh-token</Code> }} />
      </>,
    ],
    note: t("The Pipe JWT renews automatically and handles both additions and removals. No arl cookie is needed, and the complete browser cookie jar is never retained."),
  },
  amazon: {
    intro: t("Use a signed-in Amazon Music request to keep its short-lived web-player token current automatically."),
    steps: [
      <>
        <Trans i18nKey={"Open <link1/>, sign in, and open your browser’s dev tools (<code2/>, or <code3/> on Mac)."} components={{ link1: <GuideLink href="https://music.amazon.com/">music.amazon.com</GuideLink>, code2: <Code>F12</Code>, code3: <Code>⌥⌘I</Code> }} />
      </>,
      <>
        <Trans i18nKey={"In <strong1>Network</strong1>, reload the page, filter for <code2/>, and select that request."} components={{ strong1: <strong />, code2: <Code>config.json</Code> }} />
      </>,
      <>
        <Trans i18nKey={"Choose <strong1>Copy request headers</strong1> or <strong2>Copy as cURL</strong2>, then paste it into the renewal field below. Keep the complete <code3/>, <code4/>, and <code5/> headers."} components={{ strong1: <strong />, strong2: <strong />, code3: <Code>User-Agent</Code>, code4: <Code>Referer</Code>, code5: <Code>Cookie</Code> }} />
      </>,
      t("Leave the optional config.json response field blank if Amazon returns device details without an access token."),
    ],
    note: t("SoundPush replays the captured browser context against /pandaToken and rejects a connection if Amazon revokes its Music renewal cookie. Only three safe request headers and a named allowlist of authentication cookies are retained."),
  },
  apple: {
    intro: t("No developer account needed. Copy two tokens the Apple Music web player already uses."),
    steps: [
      <>
        <Trans i18nKey={"Open <link1/> and sign in."} components={{ link1: <GuideLink href="https://music.apple.com">music.apple.com</GuideLink> }} />
      </>,
      <>
        <Trans i18nKey={"Open your browser’s dev tools (<code1/>, or <code2/> on Mac) and pick the <strong3>Network</strong3> tab."} components={{ code1: <Code>F12</Code>, code2: <Code>⌥⌘I</Code>, strong3: <strong /> }} />
      </>,
      <>
        <Trans i18nKey={"Click any playlist or song, then filter the Network list for <code1/>."} components={{ code1: <Code>amp-api</Code> }} />
      </>,
      <>
        <Trans i18nKey={"Right-click any <code1/> request and choose <strong2>Copy as cURL (bash)</strong2>, or copy its <strong3>request headers</strong3>."} components={{ code1: <Code>amp-api.music.apple.com</Code>, strong2: <strong />, strong3: <strong /> }} />
      </>,
      <>{t("Paste it into the box below; the Bearer token and Media-User-Token fill themselves in. To enter them by hand instead:")}</>,
      <>
        <Trans i18nKey={"<strong1>Bearer token</strong1> = the <code2/> header value (the <code3/> prefix is optional)."} components={{ strong1: <strong />, code2: <Code>authorization</Code>, code3: <Code>Bearer </Code> }} />
      </>,
      <>
        <Trans i18nKey={"<strong1>Media-User-Token</strong1> = the <code2/> header value."} components={{ strong1: <strong />, code2: <Code>media-user-token</Code> }} />
      </>,
      <>
        <Trans i18nKey={"<strong1>Storefront</strong1> = your country code (<code2/>, <code3/>, …), optional."} components={{ strong1: <strong />, code2: <Code>us</Code>, code3: <Code>gb</Code> }} />
      </>,
    ],
    note: t("These tokens expire periodically. If Apple later shows “expired”, just re-paste them."),
  },
  ytmusic: {
    intro: t("YouTube Music uses a shared Google OAuth app configured once by the SoundPush administrator."),
    steps: [
      <>{t("Click Connect to get a short code and QR link.")}</>,
      <>{t("Open google.com/device on your phone or another device and enter the code.")}</>,
      <>{t("Approve access to YouTube Music; this window finishes automatically.")}</>,
      <>{t("In Google Testing mode new accounts must be added as test users; otherwise access is denied.")}</>,
    ],
    note: t("If the service reports that it isn't configured, ask the administrator to set the server's YouTube Music OAuth client and enable the YouTube Data API v3."),
    link: { href: 'https://www.google.com/device', label: t("Open google.com/device") },
  },
  yandex: {
    intro: t("Sign in with Yandex using a short device code, or paste your own Yandex Music OAuth token."),
    steps: [
      <>{t("Click Connect to get a short code and QR link.")}</>,
      <>{t("Open the Yandex sign-in page and enter the code; if it is unavailable, paste your token below.")}</>,
    ],
    link: { href: 'https://oauth.yandex.ru/device', label: t("Open the Yandex sign-in page") },
  },
  soundcloud: {
    intro: t("SoundCloud uses a shared SoundCloud OAuth app configured once by the SoundPush administrator."),
    steps: [
      <>{t("Click Connect, then continue to sign in on SoundCloud in the new tab.")}</>,
      <>{t("After approving access, SoundPush checks that your library is readable and marks the account connected.")}</>,
      <>{t("If the service asks for a browser verification, complete it in SoundCloud and try again.")}</>,
    ],
    note: t("On a computer you can also connect with a SoundCloud browser session using requests copied from your signed-in web player."),
  },
  lastfm: {
    intro: t("Reads your listening history. Authorize it to read a private profile and love tracks."),
    steps: [
      <>
        <Trans i18nKey={"Open <link1/>, fill in any name and description, and paste the callback URL shown below into <strong2>Callback URL</strong2>."} components={{ link1: <GuideLink href="https://www.last.fm/api/account/create">last.fm/api/account/create</GuideLink>, strong2: <strong /> }} />
      </>,
      <>
        <Trans i18nKey={"Copy the <strong1>API key</strong1> and <strong2>Shared secret</strong2> it gives you into the two fields below."} components={{ strong1: <strong />, strong2: <strong /> }} />
      </>,
      <>{t("Save and continue, then approve SoundPush on the Last.fm page that opens. That fills in your username and enables loving tracks.")}</>,
    ],
    link: { href: 'https://www.last.fm/api/account/create', label: t("Create a Last.fm API account") },
  },
  listenbrainz: {
    intro: t("Read loved recordings and playlists by username; add a user token to receive them."),
    steps: [<>{t("Choose ListenBrainz as a source to read loves and public playlists without a token. To read private playlists or receive favorites and playlists from another service, add your user token from ListenBrainz settings.")}</>],
    link: { href: 'https://listenbrainz.org/settings/', label: t("ListenBrainz") },
  },
  subsonic: {
    intro: t("Syncs playlists and starred songs already stored on your music server."),
    steps: [<>{t("Enter the server URL and your Subsonic username and password. In Docker, use a server address the container can reach.")}</>],
  },
  jellyfin: {
    intro: t("Connect Jellyfin to sync playlists with your music library and push playlist cover art. You need the server URL, an API key, and a User ID."),
    steps: [
      <>
        <Trans i18nKey={"<strong1>Server URL</strong1>: where Jellyfin runs, e.g. <code2/>. If this app runs in Docker, use <code3/> — inside the container <code4/> is the container itself, not your host."} components={{ strong1: <strong />, code2: <Code>http://localhost:8096</Code>, code3: <Code>http://host.docker.internal:8096</Code>, code4: <Code>localhost</Code> }} />
      </>,
      <>
        <Trans i18nKey={"In Jellyfin, open <strong1>Dashboard → API Keys</strong1> (under Advanced)."} components={{ strong1: <strong /> }} />
      </>,
      <>
        <Trans i18nKey={"Click <strong1>+</strong1>, name the key “SoundPush”, and copy it."} components={{ strong1: <strong /> }} />
      </>,
      <>
        <Trans i18nKey={"Paste the URL and key below. For playlist sync, enter your Jellyfin user name in <strong1>User ID</strong1>, as <strong2>Dashboard → Users</strong2> lists it. SoundPush saves the matching ID."} components={{ strong1: <strong />, strong2: <strong /> }} />
      </>,
    ],
  },
  emby: {
    intro: t("Connect to your server’s web API. You do not need to register a developer app."),
    steps: [
      <ServerAddressStep key="address" port={8096} />,
      <>{t("Open Emby Web. In your browser’s Network tab, enable Preserve log, then sign in to Emby.")}</>,
      <Trans key="step-1" i18nKey={"Filter for <code1/> and open the response. Copy <code2/> into Access token and <code3/> into User ID."} components={{ code1: <Code>AuthenticateByName</Code>, code2: <Code>AccessToken</Code>, code3: <Code>User.Id</Code> }} />,
    ],
  },
  plex: {
    intro: t("Connect to your server’s web API. You do not need to register a developer app."),
    steps: [
      <ServerAddressStep key="address" port={32400} />,
      <>{t("In Plex Web, choose a track from your server. Open its menu, select Get Info, then select View XML.")}</>,
      <Trans key="step-2" i18nKey={"Copy the value of <code1/> from the XML page’s address into Access token."} components={{ code1: <Code>X-Plex-Token</Code> }} />,
    ],
  },
  mopidy: {
    intro: t("Connect to your server’s web API. You do not need to register a developer app."),
    steps: [
      <Trans key="step-3" i18nKey={"In <code1/>, enable <code2/> and make its HTTP address reachable from SoundPush."} components={{ code1: <Code>mopidy.conf</Code>, code2: <Code>[http]</Code> }} />,
      <ServerAddressStep key="address" port={6680} />,
      <Trans key="step-4" i18nKey={"To create or edit playlists, also enable <code1/> and set <code2/>."} components={{ code1: <Code>[m3u]</Code>, code2: <Code>playlists_dir</Code> }} />,
    ],
  },
  lyrion: {
    intro: t("Connect to your server’s web API. You do not need to register a developer app."),
    steps: [
      <ServerAddressStep key="address" port={9000} />,
      <>{t("If your server asks you to sign in, enter its username and password below.")}</>,
      <>{t("To create or edit playlists, set the Playlist Folder in Lyrion’s Basic Settings.")}</>,
    ],
  },
  qqmusic: {
    intro: t("Paste a QQ Music playlist link to use it as a source."),
    steps: [
      <Trans key="step-6" i18nKey={"Open <link1>QQ Music Skills</link1>, sign in, and create an API key."} components={{ link1: <GuideLink href="https://y.qq.com/n/ryqq_v2/qqmusic_skills" /> }} />,
      <Trans key="step-7" i18nKey={"Paste the key starting with <code1/> below and select Connect. Then paste a QQ Music playlist link into Transfers."} components={{ code1: <Code>qmk-</Code> }} />,
    ],
  },
}

}

const RAW_SESSION_PLACEHOLDERS: Record<string, string> = {
  TIDAL_WEB_HEADERS: '{\n  "access_token": "…",\n  "refresh_token": "…",\n  "expires_in": 86400,\n  "scope": "r_usr w_usr"\n}',
  get QOBUZ_WEB_REQUEST() { return t('{{headers}}\n—or paste Copy as cURL—', { headers: 'X-App-Id: …\nX-User-Auth-Token: …' }) },
  get DEEZER_WEB_HEADERS() { return t('{{headers}}\n—or paste Copy as cURL—', { headers: 'authorization: Bearer …' }) },
  get DEEZER_REFRESH_TOKEN() { return t('{{headers}}\n—or paste the auth.deezer.com request as cURL—', { headers: 'Cookie: refresh-token=…' }) },
  AMAZON_MUSIC_WEB_HEADERS: '{\n  "accessToken": "…",\n  "deviceId": "…",\n  "deviceType": "…"\n}',
  get AMAZON_MUSIC_RENEWAL_REQUEST() { return t('{{headers}}\n—or paste config.json Copy as cURL—', { headers: 'User-Agent: Mozilla/5.0 …\nCookie: at-main-music=…; session-id=…' }) },
}

// How long the "Connected!" confirmation shows before the wizard auto-closes.
const SUCCESS_CLOSE_DELAY_MS = 1100
const REDIRECT_POLL_INTERVAL_MS = 2500
const ACTIVE_ATTEMPT_STATES: ConnectionAttemptState[] = ['pending', 'awaiting_user', 'exchanging']

function isActiveAttempt(attempt: ConnectionAttempt | null | undefined): boolean {
  return Boolean(attempt && ACTIVE_ATTEMPT_STATES.includes(attempt.state))
}

const CONNECTION_ERROR_MESSAGES: Record<string, string> = {
  get config_missing() { return t("This service isn't configured on the server yet. Ask the administrator to set up the shared sign-in app.") },
  get config_invalid() { return t("The provider rejected the server's app credentials. Check the OAuth client ID, secret, and enabled API.") },
  get access_denied() { return t("Access wasn't granted. If the provider app is in testing mode, add your account to its test users and try again.") },
  get expired_token() { return t("The sign-in token expired. Start the connection again.") },
  get attempt_expired() { return t("This connection attempt expired. Start again.") },
  get provider_verification_required() { return t("The provider asked for a browser verification. Complete the check on the service's website, then try again.") },
  get rate_limited() { return t("Too many attempts. Wait a moment and try again.") },
  get provider_unavailable() { return t("The provider is temporarily unavailable. Try again in a moment.") },
  get internal() { return t("Something went wrong while connecting. Try again; if it repeats, share the error ID with support.") },
}

function connectionErrorText(err: unknown): { message: string; code: string | null; errorId: string | null } {
  if (err instanceof ApiError) {
    const friendly = err.errorCode ? CONNECTION_ERROR_MESSAGES[err.errorCode] : undefined
    return { message: friendly || err.message, code: err.errorCode ?? null, errorId: err.errorId ?? null }
  }
  return { message: errorMessage(err), code: null, errorId: null }
}

function attemptFailure(attempt: ConnectionAttempt): { message: string; code: string | null; errorId: string | null } {
  const code = attempt.error_code ?? null
  if (code && CONNECTION_ERROR_MESSAGES[code]) {
    return { message: CONNECTION_ERROR_MESSAGES[code], code, errorId: attempt.error_id ?? null }
  }
  if (attempt.state === 'cancelled') {
    return { message: t("The connection attempt was cancelled."), code, errorId: attempt.error_id ?? null }
  }
  if (attempt.state === 'expired') {
    return { message: CONNECTION_ERROR_MESSAGES.attempt_expired, code: code ?? 'attempt_expired', errorId: attempt.error_id ?? null }
  }
  return {
    message: attempt.error_detail || attempt.detail || t("Unexpected response from the server."),
    code,
    errorId: attempt.error_id ?? null,
  }
}

function formatRemaining(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds))
  const minutes = Math.floor(safe / 60)
  const rest = safe % 60
  return `${minutes}:${String(rest).padStart(2, '0')}`
}

export function ConnectWizardModal({ account, open, preopenedWindow, onClose, onConnected, onChanged }: Props) {
  useTranslation()
  const [values, setValues] = useState<Record<string, string>>({})
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [attempt, setAttempt] = useState<ConnectionAttempt | null>(null)
  const [errorCode, setErrorCode] = useState<string | null>(null)
  const [errorId, setErrorId] = useState<string | null>(null)
  const [cancelling, setCancelling] = useState(false)
  const [nowMs, setNowMs] = useState(() => Date.now())
  const [directResult, setDirectResult] = useState<DirectResult | null>(null)
  const [showSuccess, setShowSuccess] = useState(false)
  const [fallbackError, setFallbackError] = useState<string | null>(null)
  const [lastfmMode, setLastfmMode] = useState<'api' | 'public'>('api')
  const isLastfm = account.provider === 'lastfm'
  const isSoundCloud = account.provider === 'soundcloud'
  const soundCloudBrowserPrimary = isSoundCloud && isSoundcloudBrowserPrimary(account)
  const isDirectServer = ['emby', 'plex', 'mopidy', 'lyrion'].includes(account.provider)
  const description = isLastfm ? t("Choose what to connect")
    : account.provider === 'listenbrainz' ? t("Read loved recordings and playlists by username; add a user token to receive them.")
    : account.playlist_browser ? t("Connect your account or open a public playlist")
    : account.provider === 'qqmusic' ? t("Connect with a QQ Music API key")
    : soundCloudBrowserPrimary ? t("Browser session")
    : isDirectServer ? t("Connect directly to your server")
    : AUTH_KIND_TITLES[account.auth_kind]
  const usesLastfmApp = isLastfm && !account.fields.some((field) => field.key === 'LASTFM_API_KEY')
  const setupAccount = useMemo(() => {
    if (!isLastfm) return account
    const keys = lastfmMode === 'public' ? ['LASTFM_API_KEY', 'LASTFM_USER']
      : ['LASTFM_API_KEY', 'LASTFM_API_SECRET']
    return { ...account, callback_url: lastfmMode === 'api' && !usesLastfmApp ? account.callback_url : null,
      fields: account.fields.filter((field) => keys.includes(field.key)).map((field) => ({ ...field, required: true })) }
  }, [account, isLastfm, lastfmMode, usesLastfmApp])

  // onConnected fires from inside timeout chains below; storing it in a ref
  // means those effects don't need the (unstable, inline-function) prop in
  // their dependency arrays.
  const onConnectedRef = useRef(onConnected)
  useEffect(() => {
    onConnectedRef.current = onConnected
  }, [onConnected])

  // Fresh state every time the wizard is opened. Pre-fill already-stored config so a
  // reconnect doesn't force re-typing everything — non-secret values come down from the
  // backend; secrets stay blank (never echoed) with a "leave blank to keep" hint below.
  useEffect(() => {
    if (!open) return
    const initial: Record<string, string> = {}
    for (const f of account.fields) if (f.value) initial[f.key] = f.value
    setValues(initial)
    setSaving(false)
    setError(null)
    setErrorCode(null)
    setErrorId(null)
    setCancelling(false)
    // Restore a persisted handshake on reload or when opening from another
    // device; keep a still-active local attempt across close/reopen.
    setAttempt((prev) => {
      if (account.connection && isActiveAttempt(account.connection)) return account.connection
      if (prev && isActiveAttempt(prev) && (prev.profile_id ?? account.id) === account.id) return prev
      return null
    })
    setDirectResult(null)
    setShowSuccess(false)
    setFallbackError(null)
    setLastfmMode('api')
    // account.fields intentionally omitted — this snapshots the stored values on open.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, account.id])

  // OAuth credentials and ListenBrainz's optional token can be reused on
  // reconnect. Other direct-submit providers require the actual values.
  // Close the blank tab pre-opened for SoundCloud if the user closes the
  // wizard before the backend returns the authorize URL.
  useEffect(() => {
    if (!open) return
    return () => closeBlankPopup(preopenedWindow)
  }, [open, preopenedWindow])

  const canKeepBlank = account.auth_kind === 'oauth_redirect' || account.auth_kind === 'oauth_device'
    || account.provider === 'listenbrainz' || account.provider === 'anghami'

  // Briefly confirm success before handing control back to the parent, which
  // closes the wizard — so "Connected!" is actually visible for a beat
  // instead of the modal vanishing the instant the backend says so.
  useEffect(() => {
    if (!showSuccess) return
    const timer = window.setTimeout(() => onConnectedRef.current(), SUCCESS_CLOSE_DELAY_MS)
    return () => window.clearTimeout(timer)
  }, [showSuccess])

  const requiredMissing = useMemo(
    () => setupAccount.fields.some((f) => f.required && !(canKeepBlank && f.secret && f.configured) && !values[f.key]?.trim()),
    [setupAccount.fields, values, canKeepBlank],
  )

  // Adopt newer attempt state pushed through GET /api/accounts (SSE refresh
  // or visibility polling) without overwriting a fresher local transition.
  useEffect(() => {
    if (!open) return
    const incoming = account.connection
    if (!incoming) return
    setAttempt((prev) => {
      if (!prev || prev.attempt_id !== incoming.attempt_id) {
        return isActiveAttempt(incoming) ? incoming : prev
      }
      const incomingTime = incoming.updated_at ?? 0
      const localTime = prev.updated_at ?? 0
      if (incomingTime < localTime) return prev
      if (incoming.state === prev.state && incoming.updated_at === prev.updated_at) return prev
      return incoming
    })
  }, [open, account.connection])

  // Local countdown for the attempt TTL. The backend also expires rows, so a
  // stale tab flips to the expired state at the same wall-clock boundary.
  useEffect(() => {
    if (!attempt || !isActiveAttempt(attempt)) return
    setNowMs(Date.now())
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000)
    return () => window.clearInterval(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [attempt?.attempt_id, attempt?.state])

  const remainingSeconds = attempt
    ? (attempt.expires_at ? Math.max(0, Math.ceil(attempt.expires_at - nowMs / 1000)) : (attempt.remaining_seconds ?? 0))
    : 0

  useEffect(() => {
    if (!attempt || !isActiveAttempt(attempt) || !attempt.expires_at) return
    if (attempt.expires_at - nowMs / 1000 > 0) return
    setAttempt((prev) => prev ? {
      ...prev,
      state: 'expired',
      error_code: prev.error_code ?? 'attempt_expired',
      updated_at: Date.now() / 1000,
    } : prev)
    setError(CONNECTION_ERROR_MESSAGES.attempt_expired)
    setErrorCode('attempt_expired')
    setErrorId(null)
  }, [attempt, nowMs])

  function applyAttemptOutcome(view: ConnectionAttempt | PollResponse) {
    const current = attempt
    if (!current) return
    const rawState = 'attempt_state' in view ? view.attempt_state : undefined
    const accountState = 'state' in view ? view.state : undefined
    const nextState: ConnectionAttemptState = rawState ?? (
      accountState === 'connected' ? 'connected'
        : accountState === 'expired' ? 'expired'
          : accountState === 'error' ? 'failed'
            : current.state
    )
    const next: ConnectionAttempt = {
      ...current,
      state: nextState,
      expires_at: ('expires_at' in view && view.expires_at) || current.expires_at,
      remaining_seconds: ('remaining_seconds' in view ? view.remaining_seconds : undefined) ?? current.remaining_seconds,
      error_code: ('error_code' in view ? view.error_code : undefined) ?? current.error_code,
      error_detail: ('error_detail' in view ? view.error_detail : undefined)
        ?? ('detail' in view ? view.detail : undefined) ?? current.error_detail,
      error_id: ('error_id' in view ? view.error_id : undefined) ?? current.error_id,
      updated_at: ('updated_at' in view && view.updated_at) || Date.now() / 1000,
      capabilities: ('capabilities' in view ? view.capabilities : undefined) ?? current.capabilities,
    }
    setAttempt(next)
    if (nextState === 'connected') {
      setError(null)
      setErrorCode(null)
      setErrorId(null)
      setShowSuccess(true)
    } else if (!isActiveAttempt(next)) {
      const failure = attemptFailure(next)
      setError(failure.message)
      setErrorCode(failure.code)
      setErrorId(failure.errorId)
    }
  }

  // oauth_device: poll the provider through the persisted attempt until it is
  // authorized, cancelled, failed, or expires. Works even when reopened after
  // a reload or server restart.
  useEffect(() => {
    if (!attempt || !isActiveAttempt(attempt) || attempt.kind !== 'device') return
    const current = attempt
    let cancelled = false
    let timer: number | undefined
    const intervalSeconds = Math.max(1, Number(current.interval) || 5)

    function schedule(ms: number) {
      if (!cancelled) timer = window.setTimeout(() => void poll(), ms)
    }

    async function poll() {
      try {
        const res = await api.pollAccount(account.id, current.attempt_id && !current.attempt_id.startsWith('local-')
          ? { attempt_id: current.attempt_id, interval: intervalSeconds }
          : { device_code: current.device_code, interval: intervalSeconds })
        if (cancelled) return
        applyAttemptOutcome(res)
        if (res.state === 'connected' || res.attempt_state === 'connected') return
        if (res.attempt_state === 'failed' || res.attempt_state === 'expired' || res.attempt_state === 'cancelled') return
        if (res.state === 'error' || res.state === 'expired') return
        schedule(intervalSeconds * 1000)
      } catch (err) {
        if (cancelled) return
        if (err instanceof ApiError && err.errorCode === 'rate_limited') {
          schedule(Math.max(intervalSeconds, 3) * 1000)
          return
        }
        if (err instanceof ApiError && ['attempt_expired', 'expired_token', 'access_denied'].includes(err.errorCode ?? '')) {
          const failure = connectionErrorText(err)
          setAttempt((prev) => prev ? { ...prev, state: 'expired', error_code: err.errorCode ?? null, error_id: err.errorId ?? null } : prev)
          setError(failure.message)
          setErrorCode(failure.code)
          setErrorId(failure.errorId)
          return
        }
        const failure = connectionErrorText(err)
        setError(failure.message)
        setErrorCode(failure.code)
        setErrorId(failure.errorId)
        schedule(intervalSeconds * 1000)
      }
    }

    function retryNow() {
      if (document.visibilityState !== 'visible' || cancelled) return
      if (timer !== undefined) window.clearTimeout(timer)
      void poll()
    }
    document.addEventListener('visibilitychange', retryNow)

    timer = window.setTimeout(() => void poll(), intervalSeconds * 1000)
    return () => {
      cancelled = true
      document.removeEventListener('visibilitychange', retryNow)
      if (timer !== undefined) window.clearTimeout(timer)
    }
  }, [attempt?.attempt_id, attempt?.kind, attempt?.state, account.id]) // eslint-disable-line react-hooks/exhaustive-deps

  // oauth_redirect: the OAuth callback finishes in the new tab we opened.
  // Poll the persisted attempt status (SSE in Accounts also refreshes it).
  useEffect(() => {
    if (!attempt || !isActiveAttempt(attempt) || attempt.kind !== 'redirect') return
    const current = attempt
    let cancelled = false
    let timer: number | undefined

    function schedule() {
      if (!cancelled) timer = window.setTimeout(() => void poll(), REDIRECT_POLL_INTERVAL_MS)
    }

    async function poll() {
      try {
        if (current.attempt_id && !current.attempt_id.startsWith('local-')) {
          const view = await api.getConnection(account.id, current.attempt_id)
          if (cancelled) return
          applyAttemptOutcome(view)
          if (!isActiveAttempt(view)) return
        } else {
          const accounts = await api.getAccounts()
          if (cancelled) return
          const latest = accounts.find((a) => a.id === account.id)
          if (latest?.state === 'connected' && !latest.authorization_pending &&
              (!isLastfm || latest.capabilities?.favorites_write)) {
            setError(null)
            setErrorCode(null)
            setErrorId(null)
            setShowSuccess(true)
            return
          }
        }
        schedule()
      } catch (err) {
        if (cancelled) return
        if (err instanceof ApiError && ['attempt_expired', 'expired_token', 'access_denied'].includes(err.errorCode ?? '')) {
          const failure = connectionErrorText(err)
          setAttempt((prev) => prev ? { ...prev, state: err.errorCode === 'access_denied' ? 'failed' : 'expired', error_code: err.errorCode ?? null, error_id: err.errorId ?? null } : prev)
          setError(failure.message)
          setErrorCode(failure.code)
          setErrorId(failure.errorId)
          return
        }
        const failure = connectionErrorText(err)
        setError(failure.message)
        setErrorCode(failure.code)
        setErrorId(failure.errorId)
        schedule()
      }
    }

    function retryNow() {
      if (document.visibilityState !== 'visible' || cancelled) return
      if (timer !== undefined) window.clearTimeout(timer)
      void poll()
    }
    document.addEventListener('visibilitychange', retryNow)

    timer = window.setTimeout(() => void poll(), REDIRECT_POLL_INTERVAL_MS)
    return () => {
      cancelled = true
      document.removeEventListener('visibilitychange', retryNow)
      if (timer !== undefined) window.clearTimeout(timer)
    }
  }, [attempt?.attempt_id, attempt?.kind, attempt?.state, account.id, isLastfm]) // eslint-disable-line react-hooks/exhaustive-deps

  function setFieldValue(key: string, value: string) {
    setValues((prev) => ({ ...prev, [key]: value }))
  }

  // Redirect/device handshakes that need no typed input start immediately:
  // selecting SoundCloud or YouTube Music/Yandex shows the sign-in step
  // without an extra Connect click. The ref keeps a failed/finished attempt
  // from auto-restarting until the modal is reopened.
  const autoStartKind = useMemo<'device' | 'redirect' | null>(() => {
    if (account.auth_kind === 'oauth_device') {
      const missingRequired = setupAccount.fields.some(
        (field) => field.required && !(field.secret && field.configured),
      )
      return missingRequired ? null : 'device'
    }
    if (autoStartsOAuthRedirect(account)) return 'redirect'
    return null
  }, [account, setupAccount.fields])
  const hasPersistedActive = Boolean(account.connection && isActiveAttempt(account.connection))
  const autoStartPending = Boolean(
    autoStartKind && !attempt && !error && !directResult && !showSuccess && !hasPersistedActive,
  )
  const autoStartedRef = useRef(false)

  // oauth_redirect / oauth_device: save app config, then begin the connect
  // handshake to get either an authorize URL or a device code.
  async function saveAndConnect() {
    setSaving(true)
    setError(null)
    setErrorCode(null)
    setErrorId(null)
    try {
      if (setupAccount.fields.length > 0) {
        // Don't overwrite a stored secret with a blank the user left in place to keep it.
        const payload = Object.fromEntries(
          setupAccount.fields
            .filter((f) => !(f.secret && f.configured && !(values[f.key] ?? '').trim()))
            .map((f) => [f.key, values[f.key] ?? '']),
        )
        await api.saveAccountConfig(account.id, payload)
      }
      const res = await api.connectAccount(account.id)
      if (res.kind === 'redirect') {
        if (res.url && preopenedWindow && !preopenedWindow.closed) {
          try {
            preopenedWindow.location.href = res.url
          } catch {
            // Fall back to the visible "Continue to sign in" link below.
            closeBlankPopup(preopenedWindow)
          }
        }
        setAttempt({
          attempt_id: res.attempt_id ?? `local-redirect-${Date.now()}`,
          profile_id: account.id,
          provider: account.provider,
          kind: 'redirect',
          state: res.state ?? 'awaiting_user',
          expires_at: res.expires_at,
          remaining_seconds: res.remaining_seconds,
          url: res.url,
          redirect_uri: res.redirect_uri,
        })
      } else if (res.kind === 'device') {
        setAttempt({
          attempt_id: res.attempt_id ?? `local-device-${Date.now()}`,
          profile_id: account.id,
          provider: account.provider,
          kind: 'device',
          state: res.state ?? 'awaiting_user',
          expires_at: res.expires_at,
          remaining_seconds: res.remaining_seconds,
          user_code: res.user_code,
          verification_url: res.verification_url,
          device_code: res.device_code,
          interval: res.interval,
          qr_svg: res.qr_svg,
        })
      } else {
        closeBlankPopup(preopenedWindow)
        setError(t("Unexpected response from the server."))
      }
    } catch (err) {
      closeBlankPopup(preopenedWindow)
      const failure = connectionErrorText(err)
      setError(failure.message)
      setErrorCode(failure.code)
      setErrorId(failure.errorId)
    } finally {
      setSaving(false)
    }
  }

  // Direct connections send their fields to /connect in one request.
  async function submitDirect() {
    setSaving(true)
    setError(null)
    setErrorCode(null)
    setErrorId(null)
    try {
      const payload = (isLastfm || canKeepBlank) ? Object.fromEntries(setupAccount.fields
        .filter((f) => !(f.secret && f.configured && !values[f.key]?.trim()))
        .map((f) => [f.key, values[f.key] ?? ''])) : values
      const res = await api.connectAccount(account.id, payload)
      if (res.kind === 'redirect' || res.kind === 'device') {
        setError(t("Unexpected response from the server."))
        return
      }
      setDirectResult({ state: res.state, detail: res.detail })
      if (res.state === 'connected') setShowSuccess(true)
    } catch (err) {
      const failure = connectionErrorText(err)
      setError(failure.message)
      setErrorCode(failure.code)
      setErrorId(failure.errorId)
    } finally {
      setSaving(false)
    }
  }

  // Yandex's fallback path: a validated access token saved through the config
  // endpoint is enough to connect; otherwise apply client overrides and start a
  // fresh device flow.
  async function saveDeviceFallback() {
    setFallbackError(null)
    const hasToken = Boolean((values.YANDEX_OAUTH_TOKEN ?? '').trim())
    if (!hasToken) {
      void saveAndConnect()
      return
    }
    setSaving(true)
    setError(null)
    setErrorCode(null)
    setErrorId(null)
    try {
      const payload = Object.fromEntries(
        setupAccount.fields
          .filter((f) => !(f.secret && f.configured && !(values[f.key] ?? '').trim()))
          .map((f) => [f.key, values[f.key] ?? '']),
      )
      await api.saveAccountConfig(account.id, payload)
      setAttempt(null)
      setShowSuccess(true)
    } catch (err) {
      setFallbackError(connectionErrorText(err).message)
    } finally {
      setSaving(false)
    }
  }

  async function cancelAttempt() {
    if (!attempt || !isActiveAttempt(attempt)) return
    setCancelling(true)
    setError(null)
    setErrorCode(null)
    setErrorId(null)
    try {
      if (attempt.attempt_id && !attempt.attempt_id.startsWith('local-')) {
        const view = await api.cancelConnection(account.id, attempt.attempt_id)
        setAttempt(view)
        if (view.state === 'cancelled') {
          const failure = attemptFailure({ ...view, state: 'cancelled' })
          setError(failure.message)
          setErrorCode(failure.code)
          setErrorId(failure.errorId)
        }
      } else {
        setAttempt({ ...attempt, state: 'cancelled' })
        setError(t("The connection attempt was cancelled."))
      }
    } catch (err) {
      const failure = connectionErrorText(err)
      setError(failure.message)
      setErrorCode(failure.code)
      setErrorId(failure.errorId)
    } finally {
      setCancelling(false)
    }
  }

  function retryAttempt() {
    setAttempt(null)
    setError(null)
    setErrorCode(null)
    setErrorId(null)
    if (isLastfm) {
      void (lastfmMode === 'api' ? saveAndConnect() : submitDirect())
    } else {
      void saveAndConnect()
    }
  }

  // Start a no-input handshake once per modal opening. Restored/active
  // attempts are left alone so reopening resumes rather than replaces them.
  // Switching a mode inside an already-open wizard (e.g. back from
  // SoundCloud's no-quota session) does not auto-start on its own.
  useEffect(() => {
    if (!open) {
      autoStartedRef.current = false
      return
    }
    if (autoStartedRef.current) return
    autoStartedRef.current = true
    if (!autoStartKind || error || directResult || showSuccess) return
    if (hasPersistedActive || isActiveAttempt(attempt)) return
    void saveAndConnect()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open])

  return (
    <Modal
      open={open}
      onClose={onClose}
      title={t("Connect {{accountName}}", { accountName: account.name })}
      description={description}
    >
      <div className="flex flex-col gap-5">
        {showSuccess ? (
          <SuccessStep accountName={account.name} />
        ) : (
          <>
            {error && !attempt && (
              <div role="alert" className="rounded-control bg-danger-soft px-3 py-2 text-sm text-danger">
                <p>{error}</p>
                {(errorCode || errorId) && (
                  <p className="mt-1 break-all font-mono text-[11px] opacity-80">
                    {errorCode && <span>{t("Error code: {{code}}", { code: errorCode })}</span>}
                    {errorCode && errorId && ' · '}
                    {errorId && <span>{t("Error ID: {{id}}", { id: errorId })}</span>}
                  </p>
                )}
              </div>
            )}

            {isLastfm && (
              <>
                <div className="flex flex-wrap gap-2" role="group" aria-label={t("Connection method")}>
                  {(['api', 'public'] as const).map((mode) => (
                    <Button key={mode} size="sm" variant={lastfmMode === mode ? 'primary' : 'secondary'}
                      aria-pressed={lastfmMode === mode} disabled={saving}
                      onClick={() => { setLastfmMode(mode); setAttempt(null); setDirectResult(null); setError(null); setErrorCode(null); setErrorId(null) }}>
                      {{ api: t("API authorization"), public: t("Public history") }[mode]}
                    </Button>
                  ))}
                </div>
                {directResult && directResult.state !== 'connected' && (
                  <p role="alert" className="rounded-control bg-warning-soft px-3 py-2 text-sm text-warning">{directResult.detail}</p>
                )}
                {attempt ? (
                  <ConnectionAttemptPanel attempt={attempt} remainingSeconds={remainingSeconds}
                    error={error} errorCode={errorCode} errorId={errorId}
                    cancelling={cancelling} onCancel={() => void cancelAttempt()}
                    onRetry={retryAttempt} />
                ) : (
                  <FieldsStep account={setupAccount} values={values} onChange={setFieldValue}
                    disabled={saving || requiredMissing} loading={saving}
                    onSubmit={() => void (lastfmMode === 'api' ? saveAndConnect() : submitDirect())}
                    submitLabel={lastfmMode === 'api' ? t("Save and continue") : t("Connect")}
                    guideOverride={usesLastfmApp ? {
                      intro: lastfmMode === 'public'
                        ? t("Enter a Last.fm username to read public history through this server’s app.")
                        : t("Continue to Last.fm to authorize your account through this server’s app."),
                      steps: [],
                    } : lastfmMode === 'public' ? {
                      intro: t("An API key and username let you read public listening history. This does not enable playlist creation or loving tracks."),
                      steps: [],
                      link: { href: 'https://www.last.fm/api/account/create', label: t("Create a Last.fm API account") },
                    } : undefined} />
                )}
              </>
            )}

            {!isLastfm && !soundCloudBrowserPrimary && account.auth_kind === 'oauth_redirect' &&
              (attempt ? (
                <ConnectionAttemptPanel attempt={attempt} remainingSeconds={remainingSeconds}
                  error={error} errorCode={errorCode} errorId={errorId}
                  cancelling={cancelling} onCancel={() => void cancelAttempt()}
                  onRetry={retryAttempt} />
              ) : autoStartPending ? <AutoStartPanel /> : (
                <FieldsStep
                  account={account}
                  values={values}
                  onChange={setFieldValue}
                  disabled={saving || requiredMissing}
                  loading={saving}
                  onSubmit={() => void saveAndConnect()}
                  submitLabel={setupAccount.fields.length === 0 ? t("Connect") : t("Save and continue")}
                />
              ))}

            {isSoundCloud && (
              <SoundCloudBrowserSection account={account} browserPrimary={soundCloudBrowserPrimary}
                onChanged={onChanged} onConnected={() => setShowSuccess(true)} />
            )}

            {account.auth_kind === 'oauth_device' &&
              (attempt ? (
                <ConnectionAttemptPanel attempt={attempt} remainingSeconds={remainingSeconds}
                  error={error} errorCode={errorCode} errorId={errorId}
                  cancelling={cancelling} onCancel={() => void cancelAttempt()}
                  onRetry={retryAttempt} />
              ) : autoStartPending ? <AutoStartPanel /> : (
                <FieldsStep
                  account={account}
                  values={values}
                  onChange={setFieldValue}
                  disabled={saving || requiredMissing}
                  loading={saving}
                  onSubmit={() => void saveAndConnect()}
                  submitLabel={setupAccount.fields.length === 0 ? t("Connect") : t("Save and continue")}
                />
              ))}

            {account.auth_kind === 'oauth_device' && setupAccount.fields.length > 0 && (attempt || autoStartPending) && (
              <details className="group rounded-control border border-border bg-surface-2/40">
                <summary className="flex cursor-pointer select-none items-center gap-2 px-3.5 py-2.5 text-sm font-medium text-text-2">
                  <LuCircleHelp className="size-4 shrink-0 text-text-3" aria-hidden="true" />
                  {t("Other ways to connect")}
                  <LuChevronDown
                    className="ms-auto size-4 shrink-0 text-text-3 transition-transform duration-fast group-open:rotate-180"
                    aria-hidden="true"
                  />
                </summary>
                <div className="border-t border-border px-3.5 py-3">
                  <FieldsStep
                    account={setupAccount}
                    values={values}
                    onChange={setFieldValue}
                    disabled={saving}
                    loading={saving}
                    onSubmit={() => void saveDeviceFallback()}
                    submitLabel={t("Save and continue")}
                    hideGuide
                    formError={fallbackError}
                  />
                </div>
              </details>
            )}

            {account.provider === 'qqmusic' && <NoQuotaModeSection account={account} onChanged={onChanged} />}
            {account.playlist_browser && (
              <PlaylistBrowserSection account={account} session={account.playlist_browser}
                onChanged={onChanged} onConnected={() => setShowSuccess(true)} />
            )}

            {(account.auth_kind === 'token_paste' || account.auth_kind === 'api_key' || account.auth_kind === 'public_link') && (
              <>
                {directResult && directResult.state !== 'connected' && (
                  <p className="rounded-control bg-warning-soft px-3 py-2 text-sm text-warning">
                    {directResult.detail || t("Could not connect with those values. Double-check them and try again.")}
                  </p>
                )}
                <FieldsStep
                  account={account}
                  values={values}
                  onChange={setFieldValue}
                  disabled={saving || requiredMissing}
                  loading={saving}
                  onSubmit={() => void submitDirect()}
                  submitLabel={t("Connect")}
                />
              </>
            )}

            {['ytmusic', 'lastfm'].includes(account.provider) &&
              <NoQuotaModeSection account={account} onChanged={onChanged} />}
          </>
        )}
      </div>
    </Modal>
  )
}

function PlaylistBrowserSection({ account, session, onChanged, onConnected }: {
  account: Account
  session: NonNullable<Account['playlist_browser']>
  onChanged: () => void
  onConnected: () => void
}) {
  useTranslation()
  const [browserRequest, setBrowserRequest] = useState('')
  const [signingCookie, setSigningCookie] = useState('')
  const audiomack = account.provider === 'audiomack'
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function changeSession(disconnect = false) {
    setBusy(true)
    setError(null)
    try {
      const response = disconnect ? await api.disablePlaylistBrowser(account.id)
        : await api.enablePlaylistBrowser(account.id, browserRequest, audiomack ? signingCookie : undefined)
      if (disconnect) onChanged()
      else if (response.state === 'connected') {
        setBrowserRequest('')
        setSigningCookie('')
        onConnected()
      } else setError(response.detail || t("Could not connect with those values. Double-check them and try again."))
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <details open={!session.active || account.state === 'expired'} className="rounded-control border border-border bg-surface-2">
      <summary className="cursor-pointer px-4 py-3 text-sm font-semibold text-text">
        {t("Sign in for private playlists")}
      </summary>
      <div className="flex flex-col gap-3 border-t border-border px-4 py-3">
        <ol className="ms-5 list-decimal space-y-2 text-sm leading-relaxed text-text-2">
          <li><Trans i18nKey={"Open the <player>web player</player> and sign in to your account."}
            components={{ player: <GuideLink href={session.login_url} /> }} /></li>
          <li>{audiomack
            ? <Trans i18nKey={"In Developer Tools → Network, filter for <request/>. Copy the request as cURL (bash)."}
                components={{ request: <Code>{session.request_hint}</Code> }} />
            : <Trans i18nKey={"Open Developer Tools → Network, then open your playlist library. Find <request/> and choose Copy → Copy as cURL (bash)."}
                components={{ request: <Code>{session.request_hint}</Code> }} />}</li>
          {audiomack && (
            <li><Trans i18nKey={"In Developer Tools → Application or Storage → Cookies, copy the <cookie/> value from <site/>."}
              components={{ cookie: <Code>osecret</Code>, site: <Code>audiomack.com</Code> }} /></li>
          )}
          <li>{t("Paste the copied request below and connect your account.")}</li>
        </ol>
        <label htmlFor="playlist-browser-request" className="text-xs font-semibold text-text-2">
          {t("Signed-in playlist request")}
        </label>
        <textarea id="playlist-browser-request" rows={4} maxLength={64_000} autoComplete="off" spellCheck={false} dir="ltr"
          className="w-full rounded-control border border-border bg-inset px-3 py-2 font-mono text-xs text-text"
          value={browserRequest} onChange={event => setBrowserRequest(event.target.value)} />
        {audiomack && (
          <TextField label={t("Signing cookie")} type="password" autoComplete="off" maxLength={600}
            value={signingCookie} onChange={event => setSigningCookie(event.target.value)} />
        )}
        {error && <p role="alert" className="text-sm text-danger">{error}</p>}
        <div className="flex flex-wrap justify-end gap-2">
          {session.active && <Button variant="ghost" size="sm" disabled={busy} onClick={() => void changeSession(true)}>
            {t("Disconnect browser session")}
          </Button>}
          <Button size="sm" loading={busy} disabled={!browserRequest.trim() || (audiomack && !signingCookie.trim())}
            onClick={() => void changeSession()}>
            {t("Connect account")}
          </Button>
        </div>
      </div>
    </details>
  )
}

function FieldsStep({
  account,
  values,
  onChange,
  disabled,
  loading,
  onSubmit,
  submitLabel,
  guideOverride,
  hideGuide = false,
  formError = null,
}: {
  account: Account
  values: Record<string, string>
  onChange: (key: string, value: string) => void
  disabled: boolean
  loading: boolean
  onSubmit: () => void
  submitLabel: string
  guideOverride?: ConnectGuideContent
  hideGuide?: boolean
  formError?: string | null
}) {
  useTranslation()
  const anghamiBrowser = account.provider === 'anghami' && account.auth_kind === 'token_paste'
  const spotifyWeb = account.provider === 'spotify' && account.auth_kind === 'token_paste'
  const handheld = useMemo(() => isHandheldDevice(), [])
  const [pasteNotice, setPasteNotice] = useState<{ key: string; message: string } | null>(null)
  const guide = guideOverride ?? (spotifyWeb ? undefined : anghamiBrowser ? {
    intro: t("Sync playlists through the signed-in Anghami web player."),
    steps: [
      <Trans key="player" i18nKey="Sign in to <player>Anghami</player> and open Your Library."
        components={{ player: <GuideLink href="https://play.anghami.com/playlists" /> }} />,
      <Trans key="request" i18nKey="Open Developer Tools → Network, reload the page, and filter for <request/>. Choose Copy → Copy as cURL (bash)."
        components={{ request: <Code>GETplaylists</Code> }} />,
      t("Paste the copied request or its sid value below."),
    ],
  } : account.auth_kind === 'public_link' ? {
    intro: t("Use public playlists as sources for sync and transfers. No developer key or sign-in is needed."),
    steps: [
      t("Open a public playlist in your browser and copy its full address."),
      t("Paste the link below and select Connect. Then use the link in an aggregate sync or in Transfers."),
    ],
  } : connectGuides()[account.provider])
  const canKeepBlank = account.auth_kind === 'oauth_redirect' || account.auth_kind === 'oauth_device'
    || account.provider === 'listenbrainz' || anghamiBrowser
  async function pasteFromClipboard(key: string) {
    setPasteNotice(null)
    try {
      const text = await navigator.clipboard.readText()
      if (!text.trim()) {
        setPasteNotice({ key, message: t("Clipboard is empty.") })
        return
      }
      onChange(key, text.trim())
    } catch {
      setPasteNotice({ key, message: t("Couldn't read the clipboard. Paste with Ctrl/⌘+V instead.") })
    }
  }

  return (
    <form
      className="flex flex-col gap-4"
      onSubmit={(e) => {
        e.preventDefault()
        onSubmit()
      }}
    >
      {spotifyWeb && (
        <>
          <p className="text-[13px] leading-relaxed text-text-2">
            {t("Use the signed-in session already in Spotify's web player. No developer app or API key is required. The cookie is checked immediately when you connect.")}
          </p>
          {handheld ? <SpotifyMobileNotice /> : (
            <>
              <LinkButton href="https://open.spotify.com" target="_blank" rel="noopener noreferrer" className="w-full justify-center sm:w-fit">
                {t("Open Spotify web player")}
                <LuExternalLink className="size-3.5 shrink-0" aria-hidden="true" />
              </LinkButton>
              <SpotifyGuide />
            </>
          )}
        </>
      )}
      {guide && !hideGuide && <ConnectGuide content={guide} />}
      {account.callback_url && (
        <div className="flex flex-col gap-2 rounded-control border border-border-strong bg-inset px-3.5 py-3">
          <p className="text-xs leading-relaxed text-text-2">
            {t("Paste this as the callback URL when you register the API application. It is asked for before any key exists, so copy it first.")}
          </p>
          <div className="flex items-center gap-2">
            <code className="min-w-0 flex-1 truncate rounded bg-surface-2 px-2 py-1.5 font-mono text-[12px] text-text" dir="ltr">
              {account.callback_url}
            </code>
            <CopyButton value={account.callback_url} />
          </div>
        </div>
      )}
      <HeaderPasteBox
        fields={account.fields}
        onFilled={(filled) => {
          for (const [key, value] of Object.entries(filled)) onChange(key, value)
        }}
      />
      {account.fields.map((field) => {
        const keepable = canKeepBlank && field.secret && field.configured
        const required = field.required && !keepable
        if (RAW_SESSION_PLACEHOLDERS[field.key]) {
          return (
            <div key={field.key} className="flex flex-col gap-1.5">
              <label htmlFor={`browser-session-${field.key}`} className="text-[12.5px] font-semibold text-text-2">
                {t(field.label)}
                {required && (
                  <>
                    {' '}<span className="text-danger" aria-hidden="true">*</span>
                    <span className="sr-only"> {t("(required)")}</span>
                  </>
                )}
              </label>
              <textarea
                id={`browser-session-${field.key}`}
                required={required}
                rows={8}
                autoComplete="off"
                dir="ltr"
                value={values[field.key] ?? ''}
                onChange={(e) => onChange(field.key, e.target.value)}
                placeholder={keepable ? t("saved — leave blank to keep") : RAW_SESSION_PLACEHOLDERS[field.key]}
                className="w-full resize-y rounded-control border border-border-strong bg-field px-3 py-2 font-mono text-xs text-text placeholder:text-text-3 focus:border-accent focus:outline-none"
              />
              {field.help && <p className="text-xs text-text-3">{linkify(t(field.help))}</p>}
            </div>
          )
        }
        return (
          <div key={field.key} className="flex flex-col gap-1">
            <TextField
              label={t(field.label)}
              labelAction={spotifyWeb && field.key === 'SPOTIFY_SP_DC' ? (
                <Button type="button" variant="ghost" size="sm"
                  icon={<LuClipboardPaste className="size-3.5" aria-hidden="true" />}
                  onClick={() => void pasteFromClipboard(field.key)}>
                  {t("Paste from clipboard")}
                </Button>
              ) : undefined}
              help={field.help ? linkify(t(field.help)) : undefined}
              type={field.secret ? "password" : "text"}
              required={required}
              placeholder={keepable && field.secret ? t("saved — leave blank to keep") : undefined}
              autoComplete="off"
              value={values[field.key] ?? ''}
              onChange={(e) => {
                if (pasteNotice?.key === field.key) setPasteNotice(null)
                onChange(field.key, e.target.value)
              }}
            />
            {pasteNotice?.key === field.key && (
              <p role="alert" className="text-xs text-danger">{pasteNotice.message}</p>
            )}
          </div>
        )
      })}
      {formError && <p role="alert" className="text-sm text-danger">{formError}</p>}
      <div className="flex justify-end">
        <Button type="submit" loading={loading} disabled={disabled}>
          {submitLabel}
        </Button>
      </div>
    </form>
  )
}

function ConnectGuide({ content }: { content: ConnectGuideContent }) {
  useTranslation()
  return (
    <details className="group rounded-control border border-border bg-surface-2/40">
      <summary className="flex cursor-pointer select-none items-center gap-2 px-3.5 py-2.5 text-sm font-medium text-text-2">
        <LuCircleHelp className="size-4 shrink-0 text-text-3" aria-hidden="true" />
        {content.title ?? t("How to get these")}
        <LuChevronDown
          className="ms-auto size-4 shrink-0 text-text-3 transition-transform duration-fast group-open:rotate-180"
          aria-hidden="true"
        />
      </summary>
      <div className="flex flex-col gap-2.5 border-t border-border px-3.5 py-3 text-[13px] leading-relaxed text-text-2">
        <p className="text-text-3">{content.intro}</p>
        <ol className="flex list-decimal flex-col gap-1.5 ps-5 marker:font-mono marker:text-xs marker:text-text-3">
          {content.steps.map((step, i) => (
            <li key={i} className="ps-1">
              {step}
            </li>
          ))}
        </ol>
        {content.note && <p className="text-xs text-text-3">{content.note}</p>}
        {content.link && (
          <a
            href={content.link.href}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex w-fit items-center gap-1.5 text-sm font-medium text-accent transition-colors duration-fast hover:underline"
          >
            {content.link.label}
            <LuExternalLink className="size-3.5 shrink-0" aria-hidden="true" />
          </a>
        )}
      </div>
    </details>
  )
}

function SpotifyGuide() {
  useTranslation()
  const [browser, setBrowser] = useState<SpotifyGuideBrowser>(() => detectSpotifyGuideBrowser())
  const tabs: { id: SpotifyGuideBrowser; label: string }[] = [
    { id: 'chromium', label: t("Chrome / Edge") },
    { id: 'firefox', label: t("Firefox") },
    { id: 'safari', label: t("Safari") },
  ]
  const steps: Record<SpotifyGuideBrowser, ReactNode[]> = {
    chromium: [
      <Trans key="chrome-1" i18nKey={"Open <link1/> in your browser and sign in."}
        components={{ link1: <GuideLink href="https://open.spotify.com">open.spotify.com</GuideLink> }} />,
      <Trans key="chrome-2" i18nKey={"Press <code1/> (or <code2/> on Mac) and open <strong3>Application</strong3> → <strong4>Cookies</strong4>."}
        components={{ code1: <Code>F12</Code>, code2: <Code>⌥⌘I</Code>, strong3: <strong />, strong4: <strong /> }} />,
    ],
    firefox: [
      <Trans key="firefox-1" i18nKey={"Open <link1/> in your browser and sign in."}
        components={{ link1: <GuideLink href="https://open.spotify.com">open.spotify.com</GuideLink> }} />,
      <Trans key="firefox-2" i18nKey={"Press <code1/> and open <strong2>Storage</strong2> → <strong3>Cookies</strong3>."}
        components={{ code1: <Code>F12</Code>, strong2: <strong />, strong3: <strong /> }} />,
    ],
    safari: [
      <Trans key="safari-1" i18nKey={"Open <link1/> in your browser and sign in."}
        components={{ link1: <GuideLink href="https://open.spotify.com">open.spotify.com</GuideLink> }} />,
      <Trans key="safari-2" i18nKey={"Turn on <strong1>Show features for web developers</strong1> in Safari Settings → Advanced, then press <code2/> and open <strong3>Storage</strong3> → <strong4>Cookies</strong4>."}
        components={{ strong1: <strong />, code2: <Code>⌥⌘I</Code>, strong3: <strong />, strong4: <strong /> }} />,
    ],
  }
  return (
    <details className="group rounded-control border border-border bg-surface-2/40">
      <summary className="flex cursor-pointer select-none items-center gap-2 px-3.5 py-2.5 text-sm font-medium text-text-2">
        <LuCircleHelp className="size-4 shrink-0 text-text-3" aria-hidden="true" />
        {t("Where to find sp_dc")}
        <LuChevronDown
          className="ms-auto size-4 shrink-0 text-text-3 transition-transform duration-fast group-open:rotate-180"
          aria-hidden="true"
        />
      </summary>
      <div className="flex flex-col gap-3 border-t border-border px-3.5 py-3 text-[13px] leading-relaxed text-text-2">
        <div role="tablist" aria-label={t("Choose your browser")} className="flex flex-wrap gap-1.5">
          {tabs.map((tab) => (
            <Button key={tab.id} type="button" role="tab" size="sm"
              variant={browser === tab.id ? 'primary' : 'secondary'}
              aria-selected={browser === tab.id}
              onClick={() => setBrowser(tab.id)}>
              {tab.label}
            </Button>
          ))}
        </div>
        <ol className="flex list-decimal flex-col gap-1.5 ps-5 marker:font-mono marker:text-xs marker:text-text-3">
          {steps[browser].map((step, i) => (
            <li key={i} className="ps-1">{step}</li>
          ))}
          <li className="ps-1">
            <Trans i18nKey={"Open <code1/>, find <code2/>, and copy its value."}
              components={{ code1: <Code>https://open.spotify.com</Code>, code2: <Code>sp_dc</Code> }} />
          </li>
        </ol>
        <p className="text-xs text-text-3">
          {t("Treat sp_dc like a password. SoundPush stores it in its private data directory and never stores your Spotify password. Re-paste it if Spotify signs the web session out.")}
        </p>
      </div>
    </details>
  )
}

function SpotifyMobileNotice() {
  useTranslation()
  const [pageUrl] = useState(() => (typeof window === 'undefined' ? '' : window.location.href))
  return (
    <div className="rounded-control border border-border bg-surface-2/40 px-3.5 py-3">
      <p className="text-sm font-semibold text-text">{t("Connect Spotify on a computer")}</p>
      <p className="mt-1 text-[13px] leading-relaxed text-text-2">
        {t("Spotify's web-player cookie can only be copied from a computer's browser developer tools. Open SoundPush on your computer to connect Spotify.")}
      </p>
      <div className="mt-2.5">
        <CopyButton value={pageUrl} label={t("Copy page link")} />
      </div>
    </div>
  )
}

function AutoStartPanel() {
  useTranslation()
  return (
    <p role="status" className="flex items-center justify-center gap-2 rounded-control border border-border bg-surface-2/40 px-3.5 py-4 text-sm text-text-2">
      <Spinner className="size-4 shrink-0" />
      {t("Preparing sign-in…")}
    </p>
  )
}

/** The primary path for providers whose fields line up with real HTTP request
 * headers (Apple's Bearer token + Media-User-Token): paste a Copy as cURL
 * command or the "copy request headers" block from dev tools and the matching
 * fields below fill themselves in. Renders nothing when the account's fields
 * don't include any header-sourced key. Manual entry below always still works. */
function HeaderPasteBox({ fields, onFilled }: { fields: AccountField[]; onFilled: (values: Record<string, string>) => void }) {
  useTranslation()
  const [raw, setRaw] = useState('')
  const [result, setResult] = useState<string[] | null>(null)

  const applicable = useMemo(() => hasHeaderPasteFields(fields.map((f) => f.key)), [fields])
  if (!applicable) return null

  function handleChange(value: string) {
    setRaw(value)
    if (!value.trim()) {
      setResult(null)
      return
    }
    const { values, matchedKeys } = parseHeaderPaste(value, fields.map((f) => f.key))
    if (matchedKeys.length > 0) onFilled(values)
    setResult(matchedKeys)
  }

  function fieldLabel(key: string): string {
    const label = fields.find((f) => f.key === key)?.label
    return label ? t(label) : key
  }

  return (
    <details open className="group rounded-control border border-border bg-surface-2/40">
      <summary className="flex cursor-pointer select-none items-center gap-2 px-3.5 py-2.5 text-sm font-medium text-text-2">
        <LuClipboardPaste className="size-4 shrink-0 text-text-3" aria-hidden="true" />
        {t("Paste request headers or cURL")}
        <LuChevronDown
          className="ms-auto size-4 shrink-0 text-text-3 transition-transform duration-fast group-open:rotate-180"
          aria-hidden="true"
        />
      </summary>
      <div className="flex flex-col gap-2.5 border-t border-border px-3.5 py-3">
        <p className="text-xs leading-relaxed text-text-3">
          {t("In your browser's dev tools, right-click the request and choose Copy as cURL (bash or cmd), or copy its request headers. Paste it here and the matching fields below fill themselves in.")}
        </p>
        <textarea
          value={raw}
          onChange={(e) => handleChange(e.target.value)}
          placeholder={t('{{headers}}\n—or paste Copy as cURL—', { headers: 'authorization: Bearer …\nmedia-user-token: …' })}
          rows={4}
          aria-label={t("Request headers or cURL")}
          className="w-full resize-y rounded-control border border-border-strong bg-field px-3 py-2 font-mono text-xs text-text placeholder:text-text-3 focus:border-accent focus:outline-none"
        />
        {result &&
          (result.length > 0 ? (
            <p className="flex items-start gap-1.5 text-xs text-success">
              <LuCheck className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
              {t("Filled {{fields}} from your paste.", { fields: new Intl.ListFormat(i18n.resolvedLanguage, { type: 'conjunction' }).format(result.map(fieldLabel)) })}
            </p>
          ) : (
            <p className="flex items-start gap-1.5 text-xs text-text-3">
              <LuCircleAlert className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
              {t("Couldn't find those headers in the paste.")}
            </p>
          ))}
      </div>
    </details>
  )
}

/** Browser session setup sits below the provider's OAuth setup. */
function NoQuotaModeSection({ account, onChanged, onConnected }: {
  account: Account
  onChanged: () => void
  onConnected?: () => void
}) {
  useTranslation()
  const lastfm = account.provider === 'lastfm'
  const qqmusic = account.provider === 'qqmusic'
  const selected = lastfm || qqmusic ? Boolean(account.browser_mode) : account.detail === YTMUSIC_BROWSER_MODE_DETAIL
  const active = selected && account.state === 'connected'
  const [headers, setHeaders] = useState('')
  const [playlistLink, setPlaylistLink] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  // A fresh paste box (and no stale error) every time the on/off state
  // itself flips, whichever side triggered it.
  useEffect(() => {
    setHeaders('')
    setPlaylistLink('')
    setError(null)
  }, [active])

  async function enable() {
    setSaving(true)
    setError(null)
    try {
      const res = await (qqmusic ? api.enableQQMusicBrowserMode(account.id, playlistLink)
        : lastfm ? api.enableLastfmBrowserMode(account.id, headers) : api.enableYtmusicBrowserMode(account.id, headers))
      if (res.state === 'connected') (onConnected ?? onChanged)()
      else setError(res.detail || (qqmusic ? t("Could not enable no-quota mode.")
        : t("Could not enable no-quota mode with those headers.")))
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setSaving(false)
    }
  }

  async function disable() {
    setSaving(true)
    setError(null)
    try {
      const disableMode = qqmusic ? api.disableQQMusicBrowserMode : lastfm ? api.disableLastfmBrowserMode
        : api.disableYtmusicBrowserMode
      await disableMode(account.id)
      onChanged()
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setSaving(false)
    }
  }

  return (
    <details className="group rounded-control border border-border bg-surface-2/40">
      <summary className="flex cursor-pointer select-none items-center gap-2 px-3.5 py-2.5 text-sm font-medium text-text-2">
        <LuInfinity className="size-4 shrink-0 text-text-3" aria-hidden="true" />
        {t("No-quota mode")}
        {active && (
          <span className="inline-flex h-5 shrink-0 items-center rounded-full bg-success-soft px-2 text-[10.5px] font-semibold text-success">
            {t("On")}
          </span>
        )}
        <LuChevronDown
          className="ms-auto size-4 shrink-0 text-text-3 transition-transform duration-fast group-open:rotate-180"
          aria-hidden="true"
        />
      </summary>
      <div className="flex flex-col gap-3 border-t border-border px-3.5 py-3">
        <p className="text-xs leading-relaxed text-text-3">
          {qqmusic
            ? t("Use the QQ Music web player to read public playlists without a developer key.")
            : lastfm
            ? t("Use your Last.fm browser session without an API key. SoundPush can read your history and love or unlove tracks. Paste fresh headers when the session expires.")
            : t("Routes reads and writes through your YT Music browser session instead of the Data API, so large syncs aren't capped by its daily quota. Each pass refreshes the session, so a paste keeps working on its own — you'll only be asked for fresh headers if syncs stop running for several days.")}
        </p>

        {(lastfm
          ? selected && (account.state === 'expired' || account.state === 'error')
          : account.state === 'expired') && (
          <p className="text-xs leading-relaxed text-warning">
            {lastfm && account.detail
              ? account.detail
              : t("The pasted session expired — no-quota mode stays selected, it just needs fresh headers below.")}
          </p>
        )}

        {error && <p className="text-xs text-danger">{error}</p>}

        {active && (
          <p className="flex items-center gap-1.5 text-xs text-success">
            <LuCheck className="size-3.5 shrink-0" aria-hidden="true" />
            {t("No-quota mode is on.")}
          </p>
        )}
        {!active && (qqmusic ? (
          <>
            <p className="text-xs text-text-2">
              <Trans i18nKey={"Open a public playlist in <link1>QQ Music</link1>, copy its address, and paste it below to check the connection."}
                components={{ link1: <GuideLink href="https://y.qq.com" /> }} />
            </p>
            <TextField label={t("Playlist link")} value={playlistLink} onChange={(event) => setPlaylistLink(event.target.value)} />
            <Button size="sm" onClick={() => void enable()} loading={saving} disabled={!playlistLink.trim()} className="w-fit">
              {t("Enable no-quota mode")}
            </Button>
          </>
        ) : (
          <>
            <ol className="flex list-decimal flex-col gap-1.5 ps-5 text-[13px] leading-relaxed text-text-2 marker:font-mono marker:text-xs marker:text-text-3">
              <li className="ps-1">
                <Trans i18nKey={"Open <link1/> and sign in."} components={{ link1: lastfm
                  ? <GuideLink href="https://www.last.fm/home">last.fm/home</GuideLink>
                  : <GuideLink href="https://music.youtube.com">music.youtube.com</GuideLink> }} />
              </li>
              <li className="ps-1">
                <Trans i18nKey={"Open your browser's dev tools (<code1/>) and pick the <strong2>Network</strong2> tab."} components={{ code1: <Code>F12</Code>, strong2: <strong /> }} />
              </li>
              {lastfm ? (
                <li className="ps-1">
                  <Trans i18nKey={"Reload the page. Right-click the <code1/> document request and choose Copy as cURL (bash), or copy its request headers. Paste the result below."} components={{ code1: <Code>home</Code> }} />
                </li>
              ) : (
                <>
                  <li className="ps-1">
                    <Trans i18nKey={"Click any playlist or song, then click any <code1/> request to <code2/>."} components={{ code1: <Code>POST</Code>, code2: <Code>music.youtube.com/youtubei/…</Code> }} />
                  </li>
                  <li className="ps-1">
                    <Trans i18nKey={"Copy its <strong1>Request Headers</strong1> (your browser's \"Copy request headers\" action) and paste them below."} components={{ strong1: <strong /> }} />
                  </li>
                </>
              )}
            </ol>
            <textarea
              value={headers}
              onChange={(e) => setHeaders(e.target.value)}
              placeholder={lastfm ? undefined : t("authority: music.youtube.com\ncookie: …\nauthorization: SAPISIDHASH …")}
              rows={4}
              aria-label={t("Raw request headers")}
              className="w-full resize-y rounded-control border border-border-strong bg-field px-3 py-2 font-mono text-xs text-text placeholder:text-text-3 focus:border-accent focus:outline-none"
            />
            <Button size="sm" onClick={() => void enable()} loading={saving}
              disabled={!headers.trim()} className="w-fit">
              {t("Enable no-quota mode")}
            </Button>
          </>
        ))}
        {selected && (
          <Button variant="secondary" size="sm" onClick={() => void disable()} loading={saving} className="w-fit">
            {lastfm || qqmusic ? t("Switch back to API access") : t("Switch back to OAuth")}
          </Button>
        )}
      </div>
    </details>
  )
}

type SoundcloudValidation =
  | { status: 'idle' }
  | { status: 'validating' }
  | { status: 'connected'; username: string | null }
  | { status: 'error'; code: string | null; detail: string | null }

const SOUNDCLOUD_VALIDATE_DEBOUNCE_MS = 700

function soundcloudBrowserErrorText(code: string | null | undefined, detail?: string | null): string {
  switch (soundcloudBrowserErrorKind(code)) {
    case 'request_missing':
      return t("The /me/library/all request wasn't found. Open soundcloud.com/you/sets, reload the page, and copy the /me/library/all request from Network.")
    case 'page_missing':
      return t("No cookies from the soundcloud.com/you/sets page were found for automatic renewal. Copy the page request too.")
    case 'request_invalid':
      return t("Couldn't parse the request. Copy it as cURL (bash) from Network.")
    case 'provider_verification_required':
      return t("SoundCloud asked for a browser verification. Complete it on soundcloud.com and paste fresh requests.")
    default:
      return (code ? CONNECTION_ERROR_MESSAGES[code] : undefined)
        || detail
        || t("Could not connect with those values. Double-check them and try again.")
  }
}

function SoundcloudMobileNotice() {
  useTranslation()
  const [pageUrl] = useState(() => (typeof window === 'undefined' ? '' : window.location.href))
  return (
    <div className="rounded-control border border-border bg-surface-2/40 px-3.5 py-3">
      <p className="text-sm font-semibold text-text">{t("Connect SoundCloud on a computer")}</p>
      <p className="mt-1 text-[13px] leading-relaxed text-text-2">
        {t("SoundCloud browser requests can only be copied from a computer's browser developer tools. Open SoundPush on your computer to connect SoundCloud.")}
      </p>
      <div className="mt-2.5">
        <CopyButton value={pageUrl} label={t("Copy page link")} />
      </div>
    </div>
  )
}

function SoundcloudBrowserHints() {
  useTranslation()
  const [browser, setBrowser] = useState<SpotifyGuideBrowser>(() => detectSpotifyGuideBrowser())
  const tabs: { id: SpotifyGuideBrowser; label: string }[] = [
    { id: 'chromium', label: t("Chrome / Edge") },
    { id: 'firefox', label: t("Firefox") },
    { id: 'safari', label: t("Safari") },
  ]
  return (
    <details className="group rounded-control border border-border bg-surface-2/40">
      <summary className="flex cursor-pointer select-none items-center gap-2 px-3.5 py-2.5 text-xs font-medium text-text-2">
        <LuCircleHelp className="size-4 shrink-0 text-text-3" aria-hidden="true" />
        {t("Where to find the requests")}
        <LuChevronDown
          className="ms-auto size-4 shrink-0 text-text-3 transition-transform duration-fast group-open:rotate-180"
          aria-hidden="true"
        />
      </summary>
      <div className="flex flex-col gap-2.5 border-t border-border px-3.5 py-3 text-[13px] leading-relaxed text-text-2">
        <div role="tablist" aria-label={t("Choose your browser")} className="flex flex-wrap gap-1.5">
          {tabs.map((tab) => (
            <Button key={tab.id} type="button" role="tab" size="sm"
              variant={browser === tab.id ? 'primary' : 'secondary'}
              aria-selected={browser === tab.id}
              onClick={() => setBrowser(tab.id)}>
              {tab.label}
            </Button>
          ))}
        </div>
        <ol className="flex list-decimal flex-col gap-1.5 ps-5 marker:font-mono marker:text-xs marker:text-text-3">
          {browser === 'safari' && (
            <li className="ps-1">
              <Trans i18nKey={"In Safari, turn on <strong1>Show features for web developers</strong1> in Settings → Advanced first."}
                components={{ strong1: <strong /> }} />
            </li>
          )}
          <li className="ps-1">
            <Trans i18nKey={"Open your browser's dev tools (<code1/>) and pick the <strong2>Network</strong2> tab."}
              components={{ code1: <Code>F12</Code>, strong2: <strong /> }} />
          </li>
          <li className="ps-1">{t("Right-click a request and choose Copy → Copy as cURL (bash).")}</li>
        </ol>
      </div>
    </details>
  )
}

function SoundCloudBrowserSection({ account, browserPrimary, onChanged, onConnected }: {
  account: Account
  browserPrimary: boolean
  onChanged: () => void
  onConnected?: () => void
}) {
  useTranslation()
  const handheld = useMemo(() => isHandheldDevice(), [])
  const selected = Boolean(account.browser_mode)
  const active = selected && account.state === 'connected' && account.browser_renewable !== false
  const [headers, setHeaders] = useState('')
  const [validation, setValidation] = useState<SoundcloudValidation>({ status: 'idle' })
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [pasteNotice, setPasteNotice] = useState<string | null>(null)

  // Fresh paste box and no stale error/validation every time the on/off state
  // flips, whichever side triggered it. Reopening the wizard unmounts this.
  useEffect(() => {
    setHeaders('')
    setError(null)
    setPasteNotice(null)
  }, [active])

  // Live-validate the pasted requests after a short debounce. Any edit resets
  // the previous outcome immediately and cancels an in-flight check.
  useEffect(() => {
    if (!headers.trim()) {
      setValidation({ status: 'idle' })
      return
    }
    setValidation({ status: 'validating' })
    let cancelled = false
    const timer = window.setTimeout(() => {
      void (async () => {
        try {
          const res = await api.validateSoundcloudBrowserMode(account.id, headers)
          if (cancelled) return
          if (res.state === 'connected') setValidation({ status: 'connected', username: res.username })
          else setValidation({ status: 'error', code: res.error_code, detail: res.detail })
        } catch (err) {
          if (cancelled) return
          setValidation({
            status: 'error',
            code: err instanceof ApiError ? err.errorCode ?? null : null,
            detail: errorMessage(err),
          })
        }
      })()
    }, SOUNDCLOUD_VALIDATE_DEBOUNCE_MS)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [headers, account.id])

  async function pasteFromClipboard() {
    setPasteNotice(null)
    try {
      const text = await navigator.clipboard.readText()
      if (!text.trim()) {
        setPasteNotice(t("Clipboard is empty."))
        return
      }
      setHeaders(text.trim())
    } catch {
      setPasteNotice(t("Couldn't read the clipboard. Paste with Ctrl/⌘+V instead."))
    }
  }

  async function connect() {
    setSaving(true)
    setError(null)
    try {
      const res = await api.enableSoundcloudBrowserMode(account.id, headers)
      if (res.state === 'connected') (onConnected ?? onChanged)()
      else setError(soundcloudBrowserErrorText(res.error_code, res.detail))
    } catch (err) {
      setError(soundcloudBrowserErrorText(
        err instanceof ApiError ? err.errorCode ?? null : null,
        errorMessage(err),
      ))
    } finally {
      setSaving(false)
    }
  }

  async function disable() {
    setSaving(true)
    setError(null)
    try {
      await api.disableSoundcloudBrowserMode(account.id)
      onChanged()
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setSaving(false)
    }
  }

  if (handheld && browserPrimary) return <SoundcloudMobileNotice />

  const canConnect = Boolean(headers.trim()) && validation.status === 'connected'
  const warning = selected && (account.browser_renewable === false || account.state === 'expired' || account.state === 'error')

  return (
    <details open={browserPrimary || undefined} className="group rounded-control border border-border bg-surface-2/40">
      <summary className="flex cursor-pointer select-none items-center gap-2 px-3.5 py-2.5 text-sm font-medium text-text-2">
        <LuInfinity className="size-4 shrink-0 text-text-3" aria-hidden="true" />
        {t("SoundCloud browser sign-in")}
        {active && (
          <span className="inline-flex h-5 shrink-0 items-center rounded-full bg-success-soft px-2 text-[10.5px] font-semibold text-success">
            {t("On")}
          </span>
        )}
        <LuChevronDown
          className="ms-auto size-4 shrink-0 text-text-3 transition-transform duration-fast group-open:rotate-180"
          aria-hidden="true"
        />
      </summary>
      <div className="flex flex-col gap-3 border-t border-border px-3.5 py-3">
        <p className="text-xs leading-relaxed text-text-3">
          {t("Use your signed-in SoundCloud browser session without a developer API key. Copy one or both requests below; SoundPush checks them before connecting.")}
        </p>

        {warning && (
          <p className="text-xs leading-relaxed text-warning">
            {account.detail || t("The SoundCloud browser session expired or can't renew automatically. Paste fresh requests below to renew it.")}
          </p>
        )}

        {error && <p role="alert" className="text-xs text-danger">{error}</p>}

        {active && (
          <p className="flex items-center gap-1.5 text-xs text-success">
            <LuCheck className="size-3.5 shrink-0" aria-hidden="true" />
            {t("Browser session is active.")}
          </p>
        )}

        <LinkButton href="https://soundcloud.com/you/sets" target="_blank" rel="noopener noreferrer"
          size="sm" variant="secondary" className="w-fit">{t('Open SoundCloud')}</LinkButton>

        <ol className="flex list-decimal flex-col gap-1.5 ps-5 text-[13px] leading-relaxed text-text-2 marker:font-mono marker:text-xs marker:text-text-3">
          <li className="ps-1">
            <Trans i18nKey={"Open <link1>soundcloud.com/you/sets</link1>, open your browser's dev tools (<code2/>), and pick the <strong3>Network</strong3> tab."}
              components={{ link1: <GuideLink href="https://soundcloud.com/you/sets" />, code2: <Code>F12</Code>, strong3: <strong /> }} />
          </li>
          <li className="ps-1">
            <Trans i18nKey={"Reload the page. Right-click the <code1>/me/library/all</code1> request and choose <strong2>Copy → Copy as cURL (bash)</strong2>."}
              components={{ code1: <Code>/me/library/all</Code>, strong2: <strong /> }} />
          </li>
          <li className="ps-1">
            <Trans i18nKey={"Right-click the <code1>you/sets</code1> document request and copy it as cURL (bash) too, or select both requests and choose <strong2>Copy all as cURL (bash)</strong2>."}
              components={{ code1: <Code>you/sets</Code>, strong2: <strong /> }} />
          </li>
          <li className="ps-1">
            {t("Paste one or both copied requests below. SoundPush checks them automatically before connecting.")}
          </li>
        </ol>

        <SoundcloudBrowserHints />

        <div className="flex flex-col gap-1.5">
          <div className="flex items-center justify-between gap-2">
            <label htmlFor="soundcloud-browser-requests" className="text-xs font-semibold text-text-2">
              {t("SoundCloud requests")}
            </label>
            <Button type="button" variant="ghost" size="sm"
              icon={<LuClipboardPaste className="size-3.5" aria-hidden="true" />}
              onClick={() => void pasteFromClipboard()}>
              {t("Paste from clipboard")}
            </Button>
          </div>
          <textarea
            id="soundcloud-browser-requests"
            value={headers}
            onChange={(event) => {
              setPasteNotice(null)
              setHeaders(event.target.value)
            }}
            placeholder={t("curl 'https://api-v2.soundcloud.com/me/library/all?…' -H 'authorization: OAuth …'\ncurl 'https://soundcloud.com/you/sets' -b '…'")}
            rows={6}
            autoComplete="off"
            spellCheck={false}
            dir="ltr"
            aria-label={t("SoundCloud requests")}
            className="w-full resize-y rounded-control border border-border-strong bg-field px-3 py-2 font-mono text-xs text-text placeholder:text-text-3 focus:border-accent focus:outline-none"
          />
          {pasteNotice && <p role="alert" className="text-xs text-danger">{pasteNotice}</p>}
          {validation.status === 'validating' && (
            <p role="status" className="flex items-center gap-1.5 text-xs text-text-3">
              <Spinner className="size-3.5 shrink-0" />
              {t("Checking…")}
            </p>
          )}
          {validation.status === 'connected' && (
            <p role="status" className="flex items-start gap-1.5 text-xs text-success">
              <LuCheck className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
              {validation.username
                ? t("Account: {{username}}", { username: validation.username })
                : t("Ready to connect")}
            </p>
          )}
          {validation.status === 'error' && (
            <p role="alert" className="flex items-start gap-1.5 text-xs text-danger">
              <LuCircleAlert className="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
              {soundcloudBrowserErrorText(validation.code, validation.detail)}
            </p>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button size="sm" onClick={() => void connect()} loading={saving}
            disabled={!canConnect} className="w-fit">
            {selected ? t('Refresh browser session') : t("Connect SoundCloud")}
          </Button>
          {selected && (
            <Button variant="secondary" size="sm" onClick={() => void disable()} loading={saving} className="w-fit">
              {canSwitchSoundcloudToOAuth(account) ? t("Switch back to OAuth") : t("Disconnect browser session")}
            </Button>
          )}
        </div>
      </div>
    </details>
  )
}

function ConnectionAttemptPanel({
  attempt,
  remainingSeconds,
  error,
  errorCode,
  errorId,
  cancelling,
  onCancel,
  onRetry,
}: {
  attempt: ConnectionAttempt
  remainingSeconds: number
  error: string | null
  errorCode: string | null
  errorId: string | null
  cancelling: boolean
  onCancel: () => void
  onRetry: () => void
}) {
  useTranslation()
  const active = isActiveAttempt(attempt)
  const terminal = !active
  const qrSrc = attempt.qr_svg
    ? `data:image/svg+xml;charset=utf-8,${encodeURIComponent(attempt.qr_svg)}`
    : null
  const interval = Math.max(1, Number(attempt.interval) || 5)
  const cancelled = attempt.state === 'cancelled'

  async function copyCodeForSignIn() {
    if (!attempt.user_code) return
    try {
      await navigator.clipboard.writeText(attempt.user_code)
    } catch {
      // The sign-in page still opens; the code stays visible for manual copy.
    }
  }

  return (
    <div className="flex flex-col gap-4">
      {active && (
        <ol className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] font-medium text-text-3" aria-label={t("Connection steps")}>
          <li className="rounded-chip bg-inset px-2 py-0.5 text-text-2">{t("1. Get the code")}</li>
          <li aria-hidden="true">→</li>
          <li className="rounded-chip bg-inset px-2 py-0.5">{t("2. Confirm in the service")}</li>
          <li aria-hidden="true">→</li>
          <li className="rounded-chip bg-inset px-2 py-0.5">{t("3. Done")}</li>
        </ol>
      )}

      {attempt.kind === 'device' && !terminal && attempt.state === 'exchanging' && (
        <p role="status" className="flex items-center justify-center gap-2 rounded-control border border-border bg-surface-2/40 px-3.5 py-4 text-sm text-text-2">
          <Spinner className="size-4 shrink-0" />
          {t("Code confirmed. Finishing the connection…")}
        </p>
      )}

      {attempt.kind === 'device' && !terminal && attempt.state !== 'exchanging' && (
        <div className="flex flex-col items-center gap-4 text-center">
          <p className="text-sm text-text-2">{t("Scan the QR code with your phone, or open the sign-in page on any device and enter this code:")}</p>
          {qrSrc && (
            <div className="rounded-card border border-border bg-white p-3">
              <img
                src={qrSrc}
                alt={t("QR code for the sign-in page")}
                width={208}
                height={208}
                className="mx-auto block size-40 touch-manipulation sm:size-52"
              />
            </div>
          )}
          <div className="flex w-full max-w-xs flex-col items-center gap-2 rounded-control border border-border bg-inset p-4">
            <span className="break-all font-mono text-[26px] font-semibold tracking-[0.12em] text-text sm:text-[30px] sm:tracking-[0.18em]" dir="ltr">
              {attempt.user_code}
            </span>
            {attempt.user_code && <CopyButton value={attempt.user_code} label={t("Copy code")} />}
          </div>
          {attempt.verification_url && (
            <LinkButton href={attempt.verification_url} target="_blank" rel="noopener noreferrer"
              className="w-full max-w-xs justify-center"
              onClick={() => void copyCodeForSignIn()}>
              {t("Open and copy code")}
            </LinkButton>
          )}
          <p className="flex flex-wrap items-center justify-center gap-1.5 text-xs text-text-3" role="status">
            <Spinner className="size-3.5 shrink-0" />
            {t("Waiting for authorization, checking automatically every {{count, number}} second.", {
              count: interval,
              defaultValue_one: 'Waiting for authorization, checking automatically every {{count, number}} second.',
              defaultValue_other: 'Waiting for authorization, checking automatically every {{count, number}} seconds.',
            })}
          </p>
        </div>
      )}

      {attempt.kind === 'redirect' && !terminal && (
        <div className="flex flex-col gap-4">
          {attempt.redirect_uri && (
            <div className="rounded-control border border-border p-3">
              <p className="text-sm font-medium text-text-2">{t("First, whitelist this exact redirect URI in your app's dashboard:")}</p>
              <div className="mt-2 flex items-center gap-2">
                <code className="min-w-0 flex-1 truncate rounded-chip bg-inset px-2 py-1.5 font-mono text-xs text-text-2" dir="ltr">
                  {attempt.redirect_uri}
                </code>
                <CopyButton value={attempt.redirect_uri} />
              </div>
            </div>
          )}
          <p className="text-sm text-text-3">
            {t("Once that's saved on their side, continue to sign in. It opens in a new tab, so come back to this one when you're done; it picks up the connection automatically.")}
          </p>
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
            {attempt.url ? (
              <LinkButton href={attempt.url} target="_blank" rel="noopener noreferrer" className="w-full justify-center sm:w-auto">
                {t("Continue to sign in")}
              </LinkButton>
            ) : <span />}
          </div>
          <p className="flex items-center gap-2 text-xs text-text-3" role="status">
            <Spinner className="size-3.5 shrink-0" />
            {t("Waiting for sign-in confirmation…")}
          </p>
        </div>
      )}

      {active && (
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border pt-3 text-xs text-text-3">
          <span role="timer" aria-live="off" className="font-mono">
            {t("Expires in {{time}}", { time: formatRemaining(remainingSeconds) })}
          </span>
          <Button variant="secondary" size="sm" loading={cancelling} onClick={onCancel}>
            {t("Cancel")}
          </Button>
        </div>
      )}

      {terminal && (
        <div className="flex flex-col gap-3">
          {attempt.state === 'exchanging' ? null : (
            <p role="alert" className="rounded-control bg-danger-soft px-3 py-2 text-sm text-danger">
              {cancelled ? t("The connection attempt was cancelled.") : error || attemptFailure(attempt).message}
            </p>
          )}
          {(errorCode || errorId || attempt.error_code || attempt.error_id) && (
            <p className="break-all font-mono text-[11px] text-text-3">
              {(errorCode ?? attempt.error_code) && <span>{t("Error code: {{code}}", { code: errorCode ?? attempt.error_code ?? '' })}</span>}
              {(errorCode ?? attempt.error_code) && (errorId ?? attempt.error_id) && ' · '}
              {(errorId ?? attempt.error_id) && <span>{t("Error ID: {{id}}", { id: errorId ?? attempt.error_id ?? '' })}</span>}
            </p>
          )}
          <Button onClick={onRetry} className="w-full sm:w-fit">
            {t("Try again")}
          </Button>
        </div>
      )}

      {active && error && (
        <p role="alert" className="rounded-control bg-warning-soft px-3 py-2 text-xs text-warning">
          {error}
        </p>
      )}
    </div>
  )
}

function SuccessStep({ accountName }: { accountName: string }) {
  useTranslation()
  return (
    <p role="status" className="flex items-center gap-2 rounded-control bg-success-soft px-3 py-2.5 text-sm text-success">
      <Trans i18nKey={"<span1> ✓ </span1> {{accountName}} is connected."} values={{ accountName: accountName }} components={{ span1: <span className="font-mono font-semibold" aria-hidden="true" /> }} />
    </p>
  )
}
