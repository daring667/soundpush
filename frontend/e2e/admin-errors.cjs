// Admin → Errors journal: summary cards, service/level/search filters, fingerprint
// groups, detail expansion, copy/acknowledge and user drill-down (all mocked).
const assert = require('node:assert/strict')
const http = require('node:http')
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright')

const NOW = Math.floor(Date.now() / 1000)

function makeEvents() {
  return [
    {
      id: 1, ts: NOW - 120, timestamp: new Date((NOW - 120) * 1000).toISOString(),
      level: 'error', error_code: 'connection_failed', error_id: 'err-spotify-1234',
      fingerprint: 'fp-spotify-1111', user_id: 'u-alice', user_login: 'alice',
      profile_id: 'profile-spotify', provider: 'spotify',
      route: '/api/accounts/spotify/connect', method: 'POST', status_code: 503,
      message: 'Spotify shared app is missing', detail: null,
      metadata: { request_id: 'req-1' }, acknowledged_at: null, alerted_at: null,
    },
    {
      id: 2, ts: NOW - 30, timestamp: new Date((NOW - 30) * 1000).toISOString(),
      level: 'error', error_code: 'sync_failed', error_id: 'err-yandex-5678',
      fingerprint: 'fp-yandex-2222', user_id: 'u-bob', user_login: 'bob',
      profile_id: 'profile-yandex', provider: 'yandex', route: 'sync_job',
      method: 'RUN', status_code: 500, message: 'Yandex sync exploded',
      detail: null, metadata: { job_id: 'job-7' }, acknowledged_at: null, alerted_at: null,
    },
  ]
}

const DETAILS = {
  1: {
    detail: 'Traceback (most recent call last)\n  RuntimeError: shared app is missing',
    metadata: { request_id: 'req-1', error_type: 'connection_error' },
  },
  2: {
    detail: 'Traceback (most recent call last)\n  RuntimeError: Yandex sync exploded',
    metadata: { job_id: 'job-7', error_type: 'SyncPassFailure', stage: 'pass' },
  },
}

const USERS = [
  {
    id: 'u-admin', username: 'owner', display_name: 'Owner', role: 'admin', disabled: false,
    created_at: 1, last_login_at: NOW, saved_tracks_count: 0, accounts_count: 0,
    sync_jobs_count: 0, links_count: 0, transfers_count: 0,
  },
  {
    id: 'u-alice', username: 'alice', display_name: 'Alice', role: 'user', disabled: false,
    created_at: 2, last_login_at: NOW, saved_tracks_count: 2, accounts_count: 1,
    sync_jobs_count: 1, links_count: 0, transfers_count: 0,
  },
  {
    id: 'u-bob', username: 'bob', display_name: 'Bob', role: 'user', disabled: false,
    created_at: 3, last_login_at: null, saved_tracks_count: 0, accounts_count: 0,
    sync_jobs_count: 0, links_count: 0, transfers_count: 0,
  },
]

const ALICE_LIBRARY = {
  total: 1,
  providers: ['spotify'],
  tracks: [{
    id: 'track-1', provider: 'spotify', track_id: 'sp-1', title: 'Night Drive',
    artist: 'AURORA', album: 'Test album', album_art: '', isrc: '', duration_ms: 215000,
    source_url: '', notes: '', added_at: 0, updated_at: 0,
  }],
}

function listed(event) {
  return {
    ...event,
    acknowledged: event.acknowledged_at != null,
    metadata: { request_id: event.metadata.request_id, ...(event.metadata.job_id ? { job_id: event.metadata.job_id } : {}) },
  }
}

function grouped(events) {
  const byFingerprint = new Map()
  for (const event of events) {
    const current = byFingerprint.get(event.fingerprint)
    if (!current) {
      byFingerprint.set(event.fingerprint, {
        fingerprint: event.fingerprint, count: 1,
        unacknowledged: event.acknowledged_at == null ? 1 : 0,
        first_seen: event.ts, last_seen: event.ts, latest: event,
      })
    } else {
      current.count += 1
      if (event.acknowledged_at == null) current.unacknowledged += 1
      current.first_seen = Math.min(current.first_seen, event.ts)
      if (event.ts >= current.last_seen) {
        current.last_seen = event.ts
        current.latest = event
      }
    }
  }
  return [...byFingerprint.values()]
    .sort((a, b) => b.last_seen - a.last_seen)
    .map(group => ({
      fingerprint: group.fingerprint,
      count: group.count,
      unacknowledged: group.unacknowledged,
      acknowledged: group.unacknowledged === 0,
      first_seen: group.first_seen,
      last_seen: group.last_seen,
      latest_timestamp: new Date(group.last_seen * 1000).toISOString(),
      level: group.latest.level,
      error_code: group.latest.error_code,
      provider: group.latest.provider,
      route: group.latest.route,
      message: group.latest.message,
      error_id: group.latest.error_id,
    }))
}

function countBy(events, field) {
  const counts = {}
  for (const event of events) counts[event[field]] = (counts[event[field]] || 0) + 1
  return counts
}

function filterEvents(events, url) {
  const provider = url.searchParams.get('provider') || ''
  const level = url.searchParams.get('level') || ''
  const userId = url.searchParams.get('user_id') || ''
  const q = (url.searchParams.get('q') || '').toLowerCase()
  const fingerprint = url.searchParams.get('fingerprint') || ''
  const errorId = url.searchParams.get('error_id') || ''
  const from = url.searchParams.get('from')
  const to = url.searchParams.get('to')
  const acknowledged = url.searchParams.get('acknowledged')
  return events.filter(event => {
    if (provider && event.provider !== provider) return false
    if (level && event.level !== level) return false
    if (userId && event.user_id !== userId) return false
    if (fingerprint && event.fingerprint !== fingerprint) return false
    if (errorId && event.error_id !== errorId) return false
    if (from && event.ts < Number(from)) return false
    if (to && event.ts > Number(to)) return false
    if (acknowledged === 'true' && event.acknowledged_at == null) return false
    if (acknowledged === 'false' && event.acknowledged_at != null) return false
    if (q) {
      const haystack = [
        event.message, event.error_id, event.user_login, event.error_code,
        event.route, event.provider, event.fingerprint,
      ].filter(Boolean).join(' ').toLowerCase()
      if (!haystack.includes(q)) return false
    }
    return true
  })
}

async function main() {
  const dist = path.resolve(__dirname, '../dist')
  const server = http.createServer((req, res) => {
    const pathname = new URL(req.url, 'http://localhost').pathname
    const asset = path.resolve(dist, '.' + pathname)
    const file = asset.startsWith(dist + path.sep) && fs.existsSync(asset) && fs.statSync(asset).isFile()
      ? asset : path.join(dist, 'index.html')
    res.setHeader('Content-Type', {
      '.js': 'text/javascript', '.css': 'text/css', '.html': 'text/html',
      '.json': 'application/json', '.svg': 'image/svg+xml', '.png': 'image/png',
    }[path.extname(file)] || 'application/octet-stream')
    if (path.extname(file) === '.html') {
      // Production injects this marker when sign-in is required; the static dist
      // has no marker, so the shell would skip loading /api/auth/session.
      const html = fs.readFileSync(file, 'utf8').replace(
        '<head>',
        '<head><meta name="soundpush-auth" content="required" />',
      )
      res.end(html)
      return
    }
    fs.createReadStream(file).pipe(res)
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  const base = `http://127.0.0.1:${server.address().port}`
  const browser = await chromium.launch({ headless: true })
  const errors = []
  const calls = []
  const events = makeEvents()
  let alertTestedAt = null

  try {
    const context = await browser.newContext({
      viewport: { width: 1280, height: 900 },
      permissions: ['clipboard-read', 'clipboard-write'],
    })
    const page = await context.newPage()
    page.on('pageerror', error => errors.push(error.message))

    await page.route('**/api/**', async route => {
      const request = route.request()
      const url = new URL(request.url())
      const method = request.method()
      const p = url.pathname
      const send = (body, status = 200) => route.fulfill({
        status, contentType: 'application/json', body: JSON.stringify(body),
      })
      calls.push({ method, path: p, query: url.searchParams, body: request.postData() })

      if (p === '/api/auth/session') {
        return send({
          enabled: true, authenticated: true, multiuser: true,
          user: { id: 'u-admin', username: 'owner', display_name: 'Owner', role: 'admin', created_at: 1 },
          providers: ['spotify', 'yandex', 'ytmusic', 'soundcloud'],
        })
      }
      if (p === '/api/admin/users' && method === 'GET') {
        return send({
          summary: { total_users: 3, active_users: 3, disabled_users: 0, admins: 1, total_saved_tracks: 2 },
          users: USERS,
        })
      }
      if (p === '/api/admin/users/u-alice' && method === 'GET') {
        return send({
          user: USERS[1],
          accounts: [{ id: 'profile-spotify', provider: 'spotify', label: 'Family', is_default: true, configured: true }],
          sync_jobs: [{ id: 'sync-1', name: 'Weekly', mode: 'oneway', enabled: true, providers: 'spotify,yandex' }],
          recent_transfers: [],
          library: ALICE_LIBRARY,
        })
      }
      if (p === '/api/admin/users/u-alice/library' && method === 'GET') {
        return send(ALICE_LIBRARY)
      }
      if (p === '/api/admin/alerts/status' && method === 'GET') {
        return send({
          enabled: false, configured: true, active: false,
          token_configured: true, chat_configured: true,
          min_level: 'warning', cooldown_seconds: 900, poll_seconds: 2,
          last_sent_at: null, last_test_at: alertTestedAt,
          last_error: null, last_error_at: null,
          pending_events: 0, pending_fingerprints: 0, test_available: true,
        })
      }
      if (p === '/api/admin/alerts/test' && method === 'POST') {
        alertTestedAt = NOW
        return send({ ok: true, sent_at: NOW, timestamp: new Date(NOW * 1000).toISOString(), chats: 1 })
      }
      if (p === '/api/admin/errors/summary' && method === 'GET') {
        const sortedGroups = grouped(events)
        return send({
          hours: 24,
          since: new Date((NOW - 24 * 3600) * 1000).toISOString(),
          total: events.length,
          unacknowledged: events.filter(event => event.acknowledged_at == null).length,
          by_level: countBy(events, 'level'),
          by_provider: countBy(events, 'provider'),
          by_error_code: countBy(events, 'error_code'),
          top_fingerprints: sortedGroups.map(group => ({
            fingerprint: group.fingerprint,
            count: group.count,
            last_seen: group.last_seen,
            error_code: group.error_code,
            provider: group.provider,
            message: group.message,
            error_id: group.error_id,
          })),
          last_event_at: Math.max(...events.map(event => event.ts)),
        })
      }
      if (p === '/api/admin/errors' && method === 'GET') {
        const filtered = filterEvents(events, url)
        const total = filtered.length
        const pageNumber = Math.max(1, Number(url.searchParams.get('page') || 1))
        const limit = Math.max(1, Number(url.searchParams.get('limit') || 50))
        const sliced = filtered.slice((pageNumber - 1) * limit, pageNumber * limit)
        return send({
          items: sliced.map(listed),
          total,
          page: pageNumber,
          limit,
          pages: Math.max(1, Math.ceil(total / limit)),
          groups: grouped(filtered),
          counts: {
            by_level: countBy(filtered, 'level'),
            by_provider: countBy(filtered, 'provider'),
            by_error_code: countBy(filtered, 'error_code'),
          },
          unacknowledged: filtered.filter(event => event.acknowledged_at == null).length,
        })
      }
      if (p === '/api/admin/errors/acknowledge' && method === 'POST') {
        const body = JSON.parse(request.postData() || '{}')
        const targets = new Set(Array.isArray(body.fingerprints) ? body.fingerprints : [body.fingerprint])
        let updated = 0
        for (const event of events) {
          if (targets.has(event.fingerprint) && event.acknowledged_at == null) {
            event.acknowledged_at = NOW
            updated += 1
          }
        }
        return send({ updated })
      }
      const detailMatch = p.match(/^\/api\/admin\/errors\/([^/]+)$/)
      if (detailMatch && method === 'GET') {
        const id = Number(detailMatch[1])
        const event = events.find(item => item.id === id)
        if (!event) return send({ detail: 'Error event not found.' }, 404)
        return send({ ...listed(event), ...DETAILS[id] })
      }
      const ackMatch = p.match(/^\/api\/admin\/errors\/([^/]+)\/acknowledge$/)
      if (ackMatch && method === 'POST') {
        const identifier = ackMatch[1]
        const event = events.find(item => item.error_id === identifier || String(item.id) === identifier)
        if (!event) return send({ detail: 'Error event not found.' }, 404)
        if (event.acknowledged_at == null) event.acknowledged_at = NOW
        return send({ ...listed(event), ...DETAILS[event.id] })
      }
      return send({})
    })
    await page.route('**/events*', route => route.fulfill({ contentType: 'text/event-stream', body: '' }))

    await page.goto(base + '/admin', { waitUntil: 'networkidle' })
    await page.waitForSelector('h1:has-text("Administration")')
    await page.getByRole('radio', { name: 'Errors', exact: true }).click()

    // Summary cards and the error list render from the journal endpoints.
    await page.locator('[data-error-row="err-yandex-5678"]').waitFor()
    await page.locator('[data-error-row="err-spotify-1234"]').waitFor()
    const summaryCard = await page.getByText('Errors (24h)', { exact: true }).locator('..').innerText()
    assert.ok(summaryCard.includes('2'), `summary shows total errors (${summaryCard})`)
    const unackedCard = await page.getByText('Unacknowledged', { exact: true }).locator('..').innerText()
    assert.ok(unackedCard.includes('2'), `summary shows unacknowledged count (${unackedCard})`)
    await page.locator('[data-error-group="fp-spotify-1111"]').waitFor()
    console.log('PASS: Errors tab lists summary, groups, and journal rows')

    // Telegram alert status and manual test delivery button.
    await page.locator('[data-alert-status="disabled"]').waitFor()
    await page.getByText('Telegram alerts', { exact: true }).waitFor()
    await page.getByText('Minimum level: warning', { exact: true }).waitFor()
    await page.getByText('Aggregation window: 15m', { exact: true }).waitFor()
    await page.getByRole('button', { name: 'Send test Telegram message', exact: true }).click()
    await page.getByText('Test message sent.', { exact: true }).waitFor()
    assert.ok(calls.some(call => call.method === 'POST' && call.path === '/api/admin/alerts/test'))
    console.log('PASS: Telegram alert status and test message button')

    // Service filter narrows the journal; clearing restores both services.
    const service = page.getByLabel('Service', { exact: true })
    await service.selectOption('yandex')
    await page.waitForFunction(() => !document.querySelector('[data-error-row="err-spotify-1234"]'))
    await page.locator('[data-error-row="err-yandex-5678"]').waitFor()
    assert.ok(calls.some(call => call.path === '/api/admin/errors' && call.query.get('provider') === 'yandex'))
    await service.selectOption('')
    await page.locator('[data-error-row="err-spotify-1234"]').waitFor()
    console.log('PASS: service filter requests provider=yandex and resets')

    // Debounced full-text search by message/ID/user.
    const search = page.getByLabel('Search errors', { exact: true })
    await search.fill('yandex')
    await page.waitForFunction(() => !document.querySelector('[data-error-row="err-spotify-1234"]'))
    await page.locator('[data-error-row="err-yandex-5678"]').waitFor()
    assert.ok(calls.some(call => call.path === '/api/admin/errors' && call.query.get('q') === 'yandex'))
    await search.fill('')
    await page.locator('[data-error-row="err-spotify-1234"]').waitFor()
    console.log('PASS: search filters by error text')

    // Fingerprint grouping and "clear filter".
    await page.locator('[data-error-group="fp-spotify-1111"] button').first().click()
    await page.getByText('Filtered by group', { exact: false }).waitFor()
    await page.waitForFunction(() => !document.querySelector('[data-error-row="err-yandex-5678"]'))
    assert.ok(calls.some(call => call.path === '/api/admin/errors' && call.query.get('fingerprint') === 'fp-spotify-1111'))
    await page.getByRole('button', { name: 'Clear filter', exact: true }).click()
    await page.locator('[data-error-row="err-yandex-5678"]').waitFor()
    await page.getByText('Filtered by group', { exact: false }).waitFor({ state: 'detached' })
    console.log('PASS: fingerprint group filter and clear')

    // Expand a row: fetches detail + metadata and shows redacted stack.
    const spotifyRow = page.locator('[data-error-row="err-spotify-1234"]')
    await spotifyRow.locator('button[aria-expanded]').click()
    await spotifyRow.getByText('Traceback (most recent call last)', { exact: false }).waitFor()
    await spotifyRow.getByText('error_type', { exact: false }).waitFor()
    assert.ok(calls.some(call => call.method === 'GET' && call.path === '/api/admin/errors/1'))

    // Copy error ID.
    await spotifyRow.getByRole('button', { name: 'Copy ID', exact: true }).click()
    await spotifyRow.getByRole('button', { name: 'Copied!', exact: true }).waitFor()
    const copied = await page.evaluate(() => navigator.clipboard.readText())
    assert.equal(copied, 'err-spotify-1234')
    console.log('PASS: row details and Copy ID work')

    // Acknowledge a single row.
    await spotifyRow.getByRole('button', { name: 'Acknowledge', exact: true }).click()
    await spotifyRow.getByText('Acknowledged', { exact: true }).waitFor()
    assert.ok(calls.some(call => call.method === 'POST' && call.path === '/api/admin/errors/1/acknowledge'))
    const unackedAfter = await page.getByText('Unacknowledged', { exact: true }).locator('..').innerText()
    assert.ok(unackedAfter.includes('1'), `single acknowledge updates summary (${unackedAfter})`)

    // Bulk acknowledge the whole fingerprint group.
    const yandexGroup = page.locator('[data-error-group="fp-yandex-2222"]')
    await yandexGroup.getByRole('button', { name: 'Acknowledge group', exact: true }).click()
    await yandexGroup.getByText('Acknowledged', { exact: true }).waitFor()
    const bulkCall = calls.find(call => call.method === 'POST' && call.path === '/api/admin/errors/acknowledge')
    assert.ok(bulkCall && JSON.parse(bulkCall.body).fingerprints.includes('fp-yandex-2222'))
    console.log('PASS: single and group acknowledge')

    // User drill-down opens the existing admin user modal.
    await spotifyRow.getByRole('button', { name: '@alice', exact: true }).click()
    const dialog = page.getByRole('dialog')
    await dialog.getByText('Family', { exact: false }).waitFor()
    await dialog.getByText('Night Drive', { exact: true }).waitFor()
    await page.keyboard.press('Escape')
    await dialog.waitFor({ state: 'detached' })
    console.log('PASS: error row links to user details')

    // Responsive: filters, groups, and rows must not overflow narrow screens.
    for (const width of [1280, 430, 375, 320]) {
      await page.setViewportSize({ width, height: 900 })
      await page.waitForTimeout(100)
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
      assert.ok(overflow <= 1, `no horizontal overflow at ${width}px (got ${overflow})`)
    }
    assert.deepEqual(errors, [], 'Browser runtime errors')
    console.log('PASS: admin errors journal stays within 320-1280px')
  } finally {
    await browser.close()
    await new Promise(resolve => server.close(resolve))
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
