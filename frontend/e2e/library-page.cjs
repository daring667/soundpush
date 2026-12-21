// Personal library search, service filters, and numbered pagination stay usable across viewports.
// Every API response is a local fixture; no music service is contacted.
const assert = require('node:assert/strict')
const http = require('node:http')
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright')

const PAGE_SIZE = 50
const TRACKS = Array.from({ length: 123 }, (_, index) => ({
  id: `track-${index + 1}`, provider: 'spotify', track_id: `spotify-${index + 1}`,
  title: index === 0 ? 'Needle Match' : `Track ${index + 1}`, artist: `Artist ${index + 1}`,
  album: 'Test album', album_art: '', isrc: '', duration_ms: 215000,
  source_url: '', notes: '', added_at: 0, updated_at: 0,
}))
const ACCOUNT = {
  id: 'spotify', provider: 'spotify', provider_name: 'Spotify', label: '', name: 'Spotify',
  state: 'connected', fields: [], transferable: true,
  capabilities: { library_read: true, library_write: true, public_playlist_read: true },
}

async function main() {
  const dist = path.resolve(__dirname, '../dist')
  const server = http.createServer((req, res) => {
    const pathname = new URL(req.url, 'http://localhost').pathname
    const asset = path.resolve(dist, '.' + pathname)
    const file = asset.startsWith(dist + path.sep) && fs.existsSync(asset) && fs.statSync(asset).isFile()
      ? asset : path.join(dist, 'index.html')
    const mime = { '.js': 'text/javascript', '.css': 'text/css', '.html': 'text/html', '.json': 'application/json', '.woff2': 'font/woff2' }
    res.setHeader('Content-Type', mime[path.extname(file)] || 'application/octet-stream')
    fs.createReadStream(file).pipe(res)
  })
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  const base = `http://127.0.0.1:${server.address().port}`
  const browser = await chromium.launch({ headless: true })
  const errors = []
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 900 } })
    page.on('pageerror', error => errors.push(error.message))
    await page.route('**/api/**', async route => {
      const request = route.request()
      const url = new URL(request.url())
      const send = body => route.fulfill({ contentType: 'application/json', body: JSON.stringify(body) })
      if (url.pathname === '/api/auth/session') return send({
        enabled: true, authenticated: true, multiuser: true,
        user: { id: 'user-1', username: 'listener', display_name: 'Listener', role: 'admin', created_at: 0 },
        providers: ['spotify', 'yandex', 'ytmusic', 'soundcloud'],
      })
      if (url.pathname === '/api/accounts') return send([ACCOUNT])
      if (url.pathname === '/api/library') {
        const query = url.searchParams.get('q') || ''
        const provider = url.searchParams.get('provider') || ''
        const filtered = TRACKS.filter(track =>
          (!query || `${track.title} ${track.artist}`.toLowerCase().includes(query.toLowerCase())) &&
          (!provider || track.provider === provider || provider === 'manual' && !track.provider))
        const offset = Number(url.searchParams.get('offset') || 0)
        const limit = Number(url.searchParams.get('limit') || PAGE_SIZE)
        return send({ tracks: filtered.slice(offset, offset + limit), total: filtered.length, providers: ['spotify'] })
      }
      if (url.pathname === '/api/settings') return send({ DISPLAY_NAME: '', DOWNLOAD_DIR: '', LOCAL_MIRROR_FORMAT: '' })
      return send([])
    })
    await page.route('**/events*', route => route.fulfill({ contentType: 'text/event-stream', body: '' }))
    await page.goto(base + '/library', { waitUntil: 'networkidle' })

    const search = page.getByRole('searchbox', { name: 'Search tracks', exact: true })
    const service = page.getByRole('combobox', { name: 'Filter by service', exact: true })
    await page.getByText('Track 2', { exact: true }).waitFor()
    const alignment = await search.evaluate(input => {
      const icon = input.parentElement.querySelector('svg')
      const inputBox = input.getBoundingClientRect()
      const iconBox = icon.getBoundingClientRect()
      return Math.abs((inputBox.top + inputBox.height / 2) - (iconBox.top + iconBox.height / 2))
    })
    assert(alignment <= 1, `Search icon should be vertically centered (difference ${alignment}px)`)

    const pagination = page.getByRole('navigation', { name: 'Page', exact: true })
    assert.equal(await pagination.getByRole('button', { name: 'Page 1', exact: true }).getAttribute('aria-current'), 'page')
    await pagination.getByRole('button', { name: 'Page 3', exact: true }).click()
    await page.getByText('Track 101', { exact: true }).waitFor()
    assert.equal(await pagination.getByRole('button', { name: 'Page 3', exact: true }).getAttribute('aria-current'), 'page')
    await pagination.getByRole('button', { name: 'Page 2', exact: true }).click()
    await page.getByText('Track 51', { exact: true }).waitFor()
    console.log('PASS: numbered pagination selects the requested page and marks it as current')

    await service.selectOption('spotify')
    await page.getByRole('button', { name: 'Clear filters', exact: true }).waitFor()
    await page.getByRole('button', { name: 'Clear filters', exact: true }).click()
    assert.equal(await service.inputValue(), '')
    assert.equal(await search.inputValue(), '')
    await search.fill('needle')
    await page.getByText('Needle Match', { exact: true }).waitFor()
    await page.getByRole('button', { name: 'Clear filters', exact: true }).click()
    await page.getByText('Track 2', { exact: true }).waitFor()
    console.log('PASS: service and text filters reset together; search input and icon remain aligned')

    for (const width of [1280, 375, 320]) {
      await page.setViewportSize({ width, height: 900 })
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, `Library must fit ${width}px`)
    }
    assert.deepEqual(errors, [], 'Browser runtime errors')
  } finally {
    await browser.close()
    await new Promise(resolve => server.close(resolve))
  }
}

main().catch(error => { console.error(error); process.exitCode = 1 })
