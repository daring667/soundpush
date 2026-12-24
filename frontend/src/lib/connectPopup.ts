/** Opens a blank tab synchronously inside the click handler, before an async
 * account lookup/connect request. The connect wizard navigates it once the
 * provider returns the authorize URL, which keeps popup blockers appeased and
 * saves the user a separate "Continue to sign in" click. */
export function preopenSoundCloudWindow(provider: string): Window | null {
  if (provider !== 'soundcloud') return null
  try {
    return window.open('about:blank', '_blank')
  } catch {
    return null
  }
}

/** Closes the pre-opened tab only while it is still the empty placeholder.
 * Reading location on a cross-origin SoundCloud tab throws, in which case the
 * user's sign-in page is intentionally left open. */
export function closeBlankPopup(popup: Window | null | undefined): void {
  if (!popup || popup.closed) return
  try {
    if (popup.location.href === 'about:blank') popup.close()
  } catch {
    // Already navigated cross-origin: leave the provider tab alone.
  }
}
