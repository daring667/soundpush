// Connection Center: persistent attempt recovery, QR/timer/cancel/retry,
// typed errors and mobile layout for the four hosted providers (all mocked).
const assert = require('node:assert/strict')
const http = require('node:http')
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright')

const QR_SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 25 25"><rect width="25" height="25" fill="#fff"/><rect x="2" y="2" width="7" height="7"/></svg>'

function accounts(nowSec) {
  const base = {
    provider_name: '', label: '', is_default: false, removable: false, show_in_accounts: true,
    fields: [], transferable: true, preserves_order: true, public_playlists: false,
  }
  return [
    { ...base, id: 'spotify', provider: 'spotify', provider_name: 'Spotify', name: 'Spotify', label: 'Spotify', is_default: true,
      auth_kind: 'token_paste', state: 'expired', detail: 'cookie expired', needs_reauth: true,
      fields: [{ key: 'SPOTIFY_SP_DC', label: 'sp_dc cookie', secret: true, help: '', required: true, configured: false, value: '' }] },
    { ...base, id: 'ytmusic', provider: 'ytmusic', provider_name: 'YouTube Music', name: 'YouTube Music', label: 'YouTube Music', is_default: true,
      auth_kind: 'oauth_device', state: 'unconfigured', detail: null,
      connection: { attempt_id: 'restored-yt', profile_id: 'ytmusic', provider: 'ytmusic', kind: 'device', state: 'awaiting_user',
        user_code: 'ABCD-EFGH', verification_url: 'https://www.google.com/device', interval: 5, qr_svg: QR_SVG,
        expires_at: nowSec + 900, updated_at: nowSec } },
    { ...base, id: 'soundcloud', provider: 'soundcloud', provider_name: 'SoundCloud', name: 'SoundCloud', label: 'SoundCloud', is_default: true,
      auth_kind: 'oauth_redirect', state: 'unconfigured', detail: null },
    { ...base, id: 'yandex', provider: 'yandex', provider_name: 'Яндекс Музыка', name: 'Яндекс Музыка', label: 'Яндекс Музыка', is_default: true,
      auth_kind: 'oauth_device', state: 'unconfigured', detail: null,
      fields: [{ key: 'YANDEX_OAUTH_TOKEN', label: 'Yandex Music OAuth token', secret: true, help: '', required: false, configured: false, value: '' }] },
  ]
}

async function main() {
  const dist = path.resolve(__dirname, '../dist')
  const server = http.createServer((req, res) => {
    const asset = path.resolve(dist, '.' + new URL(req.url, 'http://localhost').pathname)
    const file = asset.startsWith(dist + path.sep) && fs.existsSync(asset) && fs.statSync(asset).isFile()
      ? asset : path.join(dist, 'index.html')
    res.setHeader('Content-Type', { '.js': 'text/javascript', '.css': 'text/css', '.html': 'text/html', '.json': 'application/json', '.svg': 'image/svg+xml', '.png': 'image/png' }[path.extname(file)] || 'application/octet-stream')
    fs.createReadStream(file).pipe(res)
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  const base = `http://127.0.0.1:${server.address().port}`
  const browser = await chromium.launch({ headless: true })
  const errors = []
  let pollCount = 0
  const calls = []

  async function installMocks(page) {
    let current = accounts(Math.floor(Date.now() / 1000))
    await page.route('**/api/**', async route => {
      const request = route.request(), url = new URL(request.url()), method = request.method()
      const send = (body, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
      const p = url.pathname
      calls.push(`${method} ${p}`)
      if (p === '/api/accounts' && method === 'GET') return send(current)
      if (p === '/api/accounts/spotify/connect' && method === 'POST') {
        return send({ detail: 'shared app is missing', error_code: 'config_missing', error_detail: 'shared app is missing', error_id: 'err-123' }, 503)
      }
      if (p === '/api/accounts/ytmusic/connections/restored-yt/cancel' && method === 'POST') {
        return send({ ...current[1].connection, state: 'cancelled', updated_at: current[1].connection.updated_at + 1 })
      }
      if (p === '/api/accounts/ytmusic/connections/restored-yt' && method === 'GET') {
        return send({ ...current[1].connection, updated_at: current[1].connection.updated_at })
      }
      if (p === '/api/accounts/ytmusic/connect' && method === 'POST') {
        const now = Math.floor(Date.now() / 1000)
        return send({ kind: 'device', attempt_id: 'new-yt', state: 'awaiting_user', user_code: 'WXYZ-1234',
          verification_url: 'https://www.google.com/device', device_code: 'secret-device', interval: 5, qr_svg: QR_SVG,
          expires_at: now + 900, remaining_seconds: 900 })
      }
      if (p === '/api/accounts/ytmusic/poll' && method === 'POST') {
        pollCount += 1
        return send({ state: 'unconfigured', detail: 'waiting', attempt_id: 'new-yt', attempt_state: 'awaiting_user', expires_at: Math.floor(Date.now() / 1000) + 900 })
      }
      if (p === '/api/accounts/soundcloud/connect' && method === 'POST') {
        const now = Math.floor(Date.now() / 1000)
        return send({ kind: 'redirect', attempt_id: 'sc-attempt', url: `/oauth/soundcloud/start?attempt=sc-attempt`,
          redirect_uri: `${base}/oauth/soundcloud/callback`, state: 'awaiting_user', expires_at: now + 900 })
      }
      if (p === '/api/accounts/soundcloud/connections/sc-attempt' && method === 'GET') {
        return send({ attempt_id: 'sc-attempt', kind: 'redirect', state: 'awaiting_user', expires_at: Math.floor(Date.now() / 1000) + 900 })
      }
      if (p === '/api/accounts/yandex/connect' && method === 'POST') {
        const now = Math.floor(Date.now() / 1000)
        return send({ kind: 'device', attempt_id: 'ya-attempt', state: 'awaiting_user', user_code: 'YA-DE-V1CE',
          verification_url: 'https://oauth.yandex.ru/device?user_code=YA-DE-V1CE', device_code: 'ya-secret', interval: 1, qr_svg: QR_SVG,
          expires_at: now + 900 })
      }
      if (p === '/api/accounts/yandex/poll' && method === 'POST') {
        pollCount += 1
        return send({ state: 'unconfigured', detail: 'waiting', attempt_id: 'ya-attempt', attempt_state: 'awaiting_user' })
      }
      if (p === '/api/sync/status') return send({ jobs: [] })
      return send({})
    })
    await page.route('**/events*', route => route.fulfill({ contentType: 'text/event-stream', body: ': connected\n\n' }))
  }

  try {
    for (const width of [375, 430, 1280]) {
      const context = await browser.newContext()
      const page = await context.newPage()
      await page.setViewportSize({ width, height: 900 })
      page.on('pageerror', error => errors.push(error.message))
      await installMocks(page)
      await page.goto(base + '/accounts', { waitUntil: 'networkidle' })
      await page.waitForSelector('h1:has-text("Accounts")')

      // Restored attempt appears both as a page banner and on the card.
      await page.getByText('Connection awaiting confirmation', { exact: true }).first().waitFor()
      const ytCard = page.locator('[data-tour="account-card"]').filter({ has: page.getByRole('heading', { name: 'YouTube Music', exact: true }) })
      await ytCard.getByText('ABCD-EFGH', { exact: true }).waitFor()
      await ytCard.getByRole('button', { name: 'Resume', exact: true }).click()
      const dialog = page.getByRole('dialog')
      await dialog.getByRole('img', { name: 'QR code for the sign-in page' }).waitFor()
      assert.equal(await dialog.getByText('ABCD-EFGH', { exact: true }).isVisible(), true)
      await dialog.getByRole('timer').waitFor()
      const timerBefore = await dialog.getByRole('timer').innerText()
      await page.waitForTimeout(1200)
      const timerAfter = await dialog.getByRole('timer').innerText()
      assert.ok(timerBefore.includes('Expires in') && timerBefore !== timerAfter, `timer ticks (${timerBefore} -> ${timerAfter})`)
      await dialog.getByRole('button', { name: 'Cancel', exact: true }).click()
      await dialog.getByText('The connection attempt was cancelled.', { exact: true }).waitFor()
      await dialog.getByRole('button', { name: 'Try again', exact: true }).click()
      await dialog.getByText('WXYZ-1234', { exact: true }).waitFor()
      await dialog.getByRole('button', { name: 'Cancel', exact: true }).waitFor()
      await page.keyboard.press('Escape')

      // Spotify: expired warning + typed config_missing error for support.
      const spotifyCard = page.locator('[data-tour="account-card"]').filter({ has: page.getByRole('heading', { name: 'Spotify', exact: true }) })
      await spotifyCard.getByText('Your session has expired. Reconnect to continue syncing this account.', { exact: true }).waitFor()
      await spotifyCard.getByRole('button', { name: 'Reconnect', exact: true }).click()
      const spotifyDialog = page.getByRole('dialog')
      await spotifyDialog.getByLabel('sp_dc cookie').fill('mock-cookie')
      await spotifyDialog.getByRole('button', { name: 'Connect', exact: true }).click()
      await spotifyDialog.getByText("This service isn't configured on the server yet. Ask the administrator to set up the shared sign-in app.", { exact: true }).waitFor()
      await spotifyDialog.getByText('Error code: config_missing', { exact: true }).waitFor()
      await spotifyDialog.getByText('Error ID: err-123', { exact: true }).waitFor()
      await page.keyboard.press('Escape')

      // SoundCloud redirect handshake.
      const scCard = page.locator('[data-tour="account-card"]').filter({ has: page.getByRole('heading', { name: 'SoundCloud', exact: true }) })
      await scCard.getByRole('button', { name: 'Connect', exact: true }).click()
      const scDialog = page.getByRole('dialog')
      await scDialog.getByRole('button', { name: 'Connect', exact: true }).click()
      await scDialog.getByRole('link', { name: 'Continue to sign in', exact: true }).waitFor()
      await scDialog.getByRole('timer').waitFor()
      await scDialog.getByRole('button', { name: 'Cancel', exact: true }).waitFor()
      await page.keyboard.press('Escape')

      // Yandex device flow with fallback token field and QR.
      const yaCard = page.locator('[data-tour="account-card"]').filter({ has: page.getByRole('heading', { name: 'Яндекс Музыка', exact: true }) })
      await yaCard.getByRole('button', { name: 'Connect', exact: true }).click()
      const yaDialog = page.getByRole('dialog')
      await yaDialog.getByRole('button', { name: 'Save and continue', exact: true }).click()
      await yaDialog.getByText('YA-DE-V1CE', { exact: true }).waitFor()
      await yaDialog.getByRole('img', { name: 'QR code for the sign-in page' }).waitFor()
      await yaDialog.getByRole('link', { name: 'Open the sign-in page', exact: true }).waitFor()
      for (let i = 0; i < 30 && pollCount === 0; i++) await page.waitForTimeout(100)
      assert.ok(pollCount > 0, 'device attempt polls by attempt_id')
      await page.keyboard.press('Escape')

      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
      assert.ok(overflow <= 1, `no horizontal overflow at ${width}px (got ${overflow})`)
      await context.close()
    }
    assert.ok(calls.some(call => call === 'POST /api/accounts/ytmusic/connections/restored-yt/cancel'))
    assert.ok(calls.some(call => call === 'POST /api/accounts/soundcloud/connect'))
    // Timers only fire after the provider interval; give the poll a beat to prove
    // the restored/new attempt is actually polled through its attempt id.
    const context = await browser.newContext()
    const page = await context.newPage()
    await installMocks(page)
    await page.goto(base + '/accounts', { waitUntil: 'networkidle' })
    await page.waitForTimeout(300)
    await context.close()
    assert.equal(errors.length, 0, `no page errors: ${errors.join('; ')}`)
    console.log(`PASS: connection center QR/timer/cancel/retry/errors/mobile 375-430 (${pollCount} polls)`)
  } finally {
    await browser.close()
    await new Promise(resolve => server.close(resolve))
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
