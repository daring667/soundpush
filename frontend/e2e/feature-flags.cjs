// Deployment feature flags: disabled features are hidden in the UI and blocked routes
// render the unavailable fallback, while Development gets a visible DEV banner.
const assert = require('node:assert/strict')
const http = require('node:http')
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright')

const USER = { id: 'dev-user', username: 'developer', display_name: 'Developer', role: 'user' }
const PROVIDERS = ['spotify', 'yandex', 'ytmusic', 'soundcloud']
const SETTINGS = { DISPLAY_NAME: '', DOWNLOAD_DIR: '/music', LOCAL_MIRROR_FORMAT: '' }
const SYNC_STATUS = { running: false, master: true, scheduled: false, last: null, jobs: [] }

const DEV_SESSION = {
  enabled: true,
  authenticated: true,
  multiuser: true,
  user: USER,
  providers: PROVIDERS,
  environment: 'development',
  development: true,
  features: {
    library: true,
    playlists: false,
    sync: false,
    transfers: false,
    imports: false,
    playlist_backups: false,
    mappings: false,
  },
}

const PROD_SESSION = {
  enabled: true,
  authenticated: true,
  multiuser: true,
  user: USER,
  providers: PROVIDERS,
  environment: 'production',
  development: false,
  features: {
    library: true,
    playlists: true,
    sync: true,
    transfers: true,
    imports: true,
    playlist_backups: true,
    mappings: true,
  },
}

const DISABLED_PATHS = [
  '/api/links',
  '/api/playlists',
  '/api/sync',
  '/api/syncs',
  '/api/sync-history',
  '/api/transfers',
  '/api/imports',
  '/api/playlist-backups',
  '/api/resolve-cache',
]

function apiMock(session, seen) {
  return async route => {
    const req = route.request()
    const url = new URL(req.url())
    const pathname = url.pathname
    if (DISABLED_PATHS.some(prefix => pathname === prefix || pathname.startsWith(prefix + '/'))) {
      seen.push(pathname)
    }
    const send = (body, status = 200) => route.fulfill({
      status,
      contentType: 'application/json',
      body: JSON.stringify(body),
    })
    if (pathname === '/api/auth/session') return send(session)
    if (pathname === '/api/settings') return send(SETTINGS)
    if (pathname === '/api/accounts') return send([])
    if (pathname === '/api/sync/status') return send(SYNC_STATUS)
    if (pathname === '/api/syncs') return send([])
    if (pathname === '/api/library') return send({ total: 0, tracks: [], providers: [] })
    if (pathname === '/api/transfers') return send([])
    if (pathname === '/api/links' || pathname === '/api/playlists' || pathname === '/api/playlist-backups') return send([])
    return send({})
  }
}

async function main() {
  const dist = path.resolve(__dirname, '../dist')
  const server = http.createServer((req, res) => {
    const asset = path.resolve(dist, '.' + new URL(req.url, 'http://localhost').pathname)
    const file = asset.startsWith(dist + path.sep) && fs.existsSync(asset) && fs.statSync(asset).isFile()
      ? asset : path.join(dist, 'index.html')
    const mime = { '.js': 'text/javascript', '.css': 'text/css', '.html': 'text/html', '.woff2': 'font/woff2', '.svg': 'image/svg+xml' }
    res.setHeader('Content-Type', mime[path.extname(file)] || 'application/octet-stream')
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

  async function openPage(session, seen) {
    const context = await browser.newContext({ viewport: { width: 1280, height: 1000 } })
    await context.route('**/api/**', apiMock(session, seen))
    await context.route('**/events*', route => route.fulfill({ contentType: 'text/event-stream', body: '' }))
    const page = await context.newPage()
    page.setDefaultTimeout(15_000)
    return { context, page }
  }

  try {
    const seen = []
    const { context: devContext, page: dev } = await openPage(DEV_SESSION, seen)
    await dev.goto(base + '/')
    const banner = dev.locator('[data-dev-banner]')
    await banner.waitFor()
    assert.equal((await banner.innerText()).trim(), 'DEV — test version')
    const aside = dev.locator('aside')
    for (const label of ['Playlists', 'Sync', 'Transfers', 'Mappings']) {
      assert.equal(await aside.getByRole('link', { name: label, exact: true }).count(), 0, `DEV must hide the ${label} nav item`)
    }
    for (const label of ['Accounts', 'Library', 'Settings']) {
      assert.equal(await aside.getByRole('link', { name: label, exact: true }).count(), 1, `DEV must keep the ${label} nav item`)
    }
    assert.equal(await dev.locator('[data-tour="dashboard-task-0"]').count(), 1, 'Accounts guide step stays visible')
    for (const index of [1, 2, 3]) {
      assert.equal(await dev.locator(`[data-tour="dashboard-task-${index}"]`).count(), 0, 'Disabled dashboard guide tasks are hidden')
    }
    assert.equal(await dev.getByText('Auto-sync', { exact: false }).count(), 0, 'Sync controls are hidden on the dashboard')

    for (const [route, label] of [
      ['/sync', 'Sync'],
      ['/transfers', 'Transfers'],
      ['/playlists', 'Playlists'],
      ['/mappings', 'Mappings'],
      ['/playlists/create', 'Create Playlist'],
    ]) {
      await dev.goto(base + route)
      await dev.getByRole('heading', { name: 'Temporarily unavailable', exact: true }).waitFor()
      assert.equal(await dev.getByRole('link', { name: 'Back to Dashboard', exact: true }).count(), 1, `${label} fallback links home`)
      assert.equal((await dev.locator('aside').getByRole('link', { name: label === 'Create Playlist' ? 'Playlists' : label, exact: true }).count()), 0)
    }

    await dev.goto(base + '/settings?section=backups')
    await dev.getByLabel('Display name').waitFor()
    assert.equal(await dev.getByRole('link', { name: 'Playlist backups', exact: true }).count(), 0, 'Backup section tab is hidden')
    assert.equal(await dev.getByText('PLAYLIST ARCHIVE', { exact: true }).count(), 0, 'Backup settings are hidden')
    assert.equal(await dev.getByText('CREATE PLAYLIST', { exact: true }).count(), 0, 'Import settings are hidden')
    assert.equal(await dev.getByRole('link', { name: 'Downloads & Jellyfin', exact: true }).count(), 1, 'Unrelated settings stay visible')

    await dev.goto(base + '/library')
    await dev.getByRole('heading', { name: 'Library', exact: true }).waitFor()
    assert.equal(await dev.getByRole('button', { name: 'Export to playlist', exact: true }).count(), 0, 'Library export is hidden when imports are disabled')
    assert.ok(await dev.getByRole('button', { name: 'Add track', exact: true }).isVisible(), 'Library core action remains available')
    assert.deepEqual(seen, [], 'The dashboard, gated routes, settings and library must not call disabled feature APIs')
    await devContext.close()
    console.log('PASS: Development shows the DEV banner and hides/blocks every disabled feature')

    const prodSeen = []
    const { context: prodContext, page: prod } = await openPage(PROD_SESSION, prodSeen)
    await prod.goto(base + '/')
    await prod.locator('aside').waitFor()
    assert.equal(await prod.locator('[data-dev-banner]').count(), 0, 'Production must not show the DEV banner')
    for (const label of ['Playlists', 'Sync', 'Transfers', 'Mappings', 'Library']) {
      assert.equal(await prod.locator('aside').getByRole('link', { name: label, exact: true }).count(), 1, `Production shows ${label}`)
    }
    await prod.goto(base + '/sync')
    await prod.getByRole('heading', { name: 'Sync', exact: true }).first().waitFor()
    assert.equal(await prod.getByRole('heading', { name: 'Temporarily unavailable', exact: true }).count(), 0)
    await prod.goto(base + '/transfers')
    await prod.getByRole('heading', { name: 'Transfers', exact: true }).first().waitFor()
    assert.equal(await prod.getByRole('heading', { name: 'Temporarily unavailable', exact: true }).count(), 0)
    await prod.goto(base + '/library')
    await prod.getByRole('heading', { name: 'Library', exact: true }).waitFor()
    assert.equal(await prod.getByRole('button', { name: 'Export to playlist', exact: true }).count(), 1, 'Production keeps library export when imports are enabled')
    await prodContext.close()
    console.log('PASS: Production keeps every enabled feature and has no DEV banner')
  } finally {
    await browser.close()
    await new Promise(resolve => server.close(resolve))
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
