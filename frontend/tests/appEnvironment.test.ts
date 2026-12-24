import assert from 'node:assert/strict'
import { test } from 'node:test'

import { FEATURE_NAMES, resolveEnvironment } from '../src/hooks/useAppEnvironment.ts'

test('missing environment metadata keeps every feature enabled for backward compatibility', () => {
  const environment = resolveEnvironment({ enabled: true, authenticated: true })
  assert.equal(environment.environment, 'production')
  assert.equal(environment.development, false)
  assert.deepEqual(Object.keys(environment.features), FEATURE_NAMES)
  for (const name of FEATURE_NAMES) assert.equal(environment.enabled(name), true)
})

test('development sessions expose the DEV flag and per-feature switches', () => {
  const environment = resolveEnvironment({
    enabled: true,
    authenticated: true,
    environment: 'development',
    development: true,
    features: { imports: false, sync: false, transfers: false },
  })
  assert.equal(environment.environment, 'development')
  assert.equal(environment.development, true)
  assert.equal(environment.enabled('imports'), false)
  assert.equal(environment.enabled('sync'), false)
  assert.equal(environment.enabled('transfers'), false)
  assert.equal(environment.enabled('library'), true)
  assert.equal(environment.enabled('playlist_backups'), true)
})
