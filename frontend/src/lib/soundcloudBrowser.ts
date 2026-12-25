type SoundcloudBrowserAccountShape = {
  browser_mode?: boolean
  error_code?: string | null
  callback_url?: string | null
}

/** SoundCloud's browser-session flow is the primary path whenever the server
 * has no OAuth app configured, or the account is already using a browser
 * session. Otherwise the hosted OAuth redirect sign-in stays primary. */
export function isSoundcloudBrowserPrimary(account: SoundcloudBrowserAccountShape): boolean {
  return account.error_code === 'config_missing' || Boolean(account.browser_mode)
}

/** OAuth sign-in is only offered to SoundCloud when the server actually has a
 * working OAuth app and the account isn't currently on a browser session. */
export function showsSoundcloudOAuth(account: SoundcloudBrowserAccountShape): boolean {
  return !isSoundcloudBrowserPrimary(account)
}

/** "Switch back to OAuth" is only actionable when the OAuth app is configured
 * and advertised a callback URL. */
export function canSwitchSoundcloudToOAuth(account: SoundcloudBrowserAccountShape): boolean {
  return account.error_code !== 'config_missing' && Boolean(account.callback_url)
}

export type SoundcloudBrowserErrorKind =
  | 'request_missing'
  | 'page_missing'
  | 'request_invalid'
  | 'provider_verification_required'
  | 'shared'

/** Classifies a browser-session validation/enable error code. The four
 * browser-specific codes get dedicated guidance; everything else reuses the
 * shared connection error copy (or the backend's detail). */
export function soundcloudBrowserErrorKind(code?: string | null): SoundcloudBrowserErrorKind {
  switch (code) {
    case 'request_missing':
    case 'page_missing':
    case 'request_invalid':
    case 'provider_verification_required':
      return code
    default:
      return 'shared'
  }
}
