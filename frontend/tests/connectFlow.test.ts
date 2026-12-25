import assert from 'node:assert/strict'
import { test } from 'node:test'

import { autoStartsOAuthRedirect, closeBlankPopup, preopenOAuthWindow, preopenSoundCloudWindow } from '../src/lib/connectPopup.ts'
import { canSwitchSoundcloudToOAuth, isSoundcloudBrowserPrimary, showsSoundcloudOAuth, soundcloudBrowserErrorKind } from '../src/lib/soundcloudBrowser.ts'
import { detectSpotifyGuideBrowser, isHandheldDevice } from '../src/lib/spotifyConnect.ts'

test('Spotify guide detects handheld browsers and defaults to the right browser tab', () => {
  assert.equal(isHandheldDevice('Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) Mobile/15E148'), true)
  assert.equal(isHandheldDevice('Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36'), true)
  assert.equal(isHandheldDevice('Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/537.36 Chrome/131.0 Safari/537.36'), false)
  assert.equal(detectSpotifyGuideBrowser('Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/537.36 Chrome/131.0 Safari/537.36'), 'chromium')
  assert.equal(detectSpotifyGuideBrowser('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Edg/131.0'), 'chromium')
  assert.equal(detectSpotifyGuideBrowser('Mozilla/5.0 (Macintosh; Intel Mac OS X 14.5; rv:131.0) Gecko/20100101 Firefox/131.0'), 'firefox')
  assert.equal(detectSpotifyGuideBrowser('Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 Version/18.0 Safari/605.1.15'), 'safari')
})

test('SoundCloud pre-opens a blank tab only for its redirect flow and closes it if unused', () => {
  const opened: Array<[string, string]> = []
  let closed = 0
  let href = 'about:blank'
  const popup = {
    get closed() { return false },
    get location() {
      return {
        get href() { return href },
        set href(value: string) { href = value },
      }
    },
    close() { closed += 1 },
  }
  const originalWindow = (globalThis as { window?: unknown }).window
  ;(globalThis as { window?: unknown }).window = {
    open: (url: string, target: string) => {
      opened.push([url, target])
      return popup
    },
  }
  try {
    const openedPopup = preopenSoundCloudWindow('soundcloud')
    assert.equal(openedPopup, popup)
    assert.deepEqual(opened, [['about:blank', '_blank']])
    assert.equal(preopenSoundCloudWindow('spotify'), null)
    assert.equal(preopenSoundCloudWindow('ytmusic'), null)
    assert.equal(preopenOAuthWindow('spotify'), popup)
    assert.equal(preopenOAuthWindow('ytmusic'), null)
    closeBlankPopup(openedPopup)
    assert.equal(closed, 1)
    href = 'https://soundcloud.com/connect'
    closeBlankPopup(openedPopup)
    assert.equal(closed, 1, 'a navigated sign-in tab stays open')
  } finally {
    ;(globalThis as { window?: unknown }).window = originalWindow
  }
})

test('SoundCloud browser sign-in is primary without an OAuth app or once browser mode is on', () => {
  const oauthReady = { error_code: null, browser_mode: false, callback_url: 'https://example.test/callback' }
  assert.equal(isSoundcloudBrowserPrimary(oauthReady), false)
  assert.equal(showsSoundcloudOAuth(oauthReady), true)
  assert.equal(canSwitchSoundcloudToOAuth(oauthReady), true)

  const missingApp = { ...oauthReady, error_code: 'config_missing', callback_url: null }
  assert.equal(isSoundcloudBrowserPrimary(missingApp), true)
  assert.equal(showsSoundcloudOAuth(missingApp), false)
  assert.equal(canSwitchSoundcloudToOAuth(missingApp), false)

  const browserOn = { ...oauthReady, browser_mode: true }
  assert.equal(isSoundcloudBrowserPrimary(browserOn), true)
  assert.equal(showsSoundcloudOAuth(browserOn), false)
  assert.equal(canSwitchSoundcloudToOAuth(browserOn), true)
})

test('SoundCloud browser errors keep dedicated guidance and share the rest', () => {
  assert.equal(soundcloudBrowserErrorKind('request_missing'), 'request_missing')
  assert.equal(soundcloudBrowserErrorKind('page_missing'), 'page_missing')
  assert.equal(soundcloudBrowserErrorKind('request_invalid'), 'request_invalid')
  assert.equal(soundcloudBrowserErrorKind('provider_verification_required'), 'provider_verification_required')
  assert.equal(soundcloudBrowserErrorKind('access_denied'), 'shared')
  assert.equal(soundcloudBrowserErrorKind('rate_limited'), 'shared')
  assert.equal(soundcloudBrowserErrorKind(null), 'shared')
})

test('redirect sign-in auto-starts for configured SoundCloud and Spotify accounts only', () => {
  const base = { provider: 'spotify', auth_kind: 'oauth_redirect', browser_mode: false, error_code: null }
  assert.equal(autoStartsOAuthRedirect(base), true)
  assert.equal(autoStartsOAuthRedirect({ ...base, error_code: 'config_missing' }), false)
  assert.equal(autoStartsOAuthRedirect({ ...base, auth_kind: 'token_paste' }), false)
  assert.equal(autoStartsOAuthRedirect({ ...base, provider: 'soundcloud' }), true)
  assert.equal(autoStartsOAuthRedirect({ ...base, provider: 'soundcloud', browser_mode: true }), false)
  assert.equal(autoStartsOAuthRedirect({ ...base, provider: 'ytmusic', auth_kind: 'oauth_device' }), false)
})
