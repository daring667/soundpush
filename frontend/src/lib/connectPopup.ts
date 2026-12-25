const OAUTH_REDIRECT_PROVIDERS = new Set(['soundcloud', 'spotify'])

type OAuthAccountShape = {
  provider: string
  auth_kind: string
  browser_mode?: boolean
  error_code?: string | null
}

/** Whether opening the connect wizard should immediately start the redirect
 * OAuth handshake in a pre-opened tab for this account. */
export function autoStartsOAuthRedirect(account: OAuthAccountShape): boolean {
  return OAUTH_REDIRECT_PROVIDERS.has(account.provider)
    && account.auth_kind === 'oauth_redirect'
    && !account.browser_mode
    && account.error_code !== 'config_missing'
}

function openBlankTab(): Window | null {
  try {
    return window.open('about:blank', '_blank')
  } catch {
    return null
  }
}

/** Opens a blank tab synchronously inside the click handler, before an async
 * account lookup/connect request. The connect wizard navigates it once the
 * provider returns the authorize URL, which keeps popup blockers appeased and
 * saves the user a separate "Continue to sign in" click. */
export function preopenOAuthWindow(provider: string): Window | null {
  if (!OAUTH_REDIRECT_PROVIDERS.has(provider)) return null
  return openBlankTab()
}

export function preopenSoundCloudWindow(provider: string): Window | null {
  if (provider !== 'soundcloud') return null
  return openBlankTab()
}

/** Closes the pre-opened tab only while it is still the empty placeholder.
 * Reading location on a cross-origin provider tab throws, in which case the
 * user's sign-in page is intentionally left open. */
export function closeBlankPopup(popup: Window | null | undefined): void {
  if (!popup || popup.closed) return
  try {
    if (popup.location.href === 'about:blank') popup.close()
  } catch {
    // Already navigated cross-origin: leave the provider tab alone.
  }
}
