// Proxy helper tests: normalization and direct-vs-network dispatcher behavior.
import { assert, test } from 'orca/testing'
import { DEFAULT_PROXY, normalizeProxy, dispatcherFor, proxyUnavailable } from './proxy.ts'

test('normalizeProxy falls back to direct for missing/invalid values', () => {
  assert.deepEqual(normalizeProxy(undefined), DEFAULT_PROXY)
  assert.deepEqual(normalizeProxy(null), DEFAULT_PROXY)
  assert.deepEqual(normalizeProxy({ mode: 'bogus', url: 'x' }), { mode: 'direct', url: 'x' })
  assert.deepEqual(normalizeProxy({ mode: 'network', url: '  http://127.0.0.1:7890  ' }), { mode: 'network', url: 'http://127.0.0.1:7890' })
})

test('dispatcherFor returns null for direct and for network without a url', () => {
  assert.equal(dispatcherFor({ mode: 'direct', url: 'http://127.0.0.1:7890' }), null)
  assert.equal(dispatcherFor({ mode: 'network', url: '' }), null)
  assert.equal(dispatcherFor(null), null)
})

test('proxyUnavailable is false for direct or empty url', () => {
  assert.equal(proxyUnavailable({ mode: 'direct', url: '' }), false)
  assert.equal(proxyUnavailable({ mode: 'network', url: '' }), false)
})
