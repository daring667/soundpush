export type SpotifyGuideBrowser = 'chromium' | 'firefox' | 'safari'

function currentUserAgent(): string {
  return typeof navigator === 'undefined' ? '' : navigator.userAgent
}

/** Handheld browsers cannot open desktop developer tools, so the Spotify
 * cookie instructions are impossible there. Kept as a pure helper so tests can
 * exercise the detection without a browser. */
export function isHandheldDevice(userAgent: string = currentUserAgent()): boolean {
  return /Android|iPhone|iPad|iPod|Mobile/i.test(userAgent)
}

/** Chooses the initially selected browser tab for the Spotify sp_dc guide. */
export function detectSpotifyGuideBrowser(userAgent: string = currentUserAgent()): SpotifyGuideBrowser {
  if (/Firefox\//.test(userAgent)) return 'firefox'
  if (/Safari\//.test(userAgent) && !/Chrome|Chromium|Edg\//.test(userAgent)) return 'safari'
  return 'chromium'
}
