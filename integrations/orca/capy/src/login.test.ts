// Login-blob parsing and credential derivation tests: no network involved.
import { assert, test } from 'orca/testing'
import { credentialOf, parseLoginBlob, pairsOf, CapyError } from './login.ts'

test('parseLoginBlob accepts a raw cookie string', () => {
  const cookie = '__client=abc.def.ghi; __session=xyz.123.456; clerk_active_context=sid_1:other'
  const parsed = parseLoginBlob(cookie)
  assert.match(parsed, /__client=abc\.def\.ghi/)
  assert.match(parsed, /clerk_active_context=sid_1:other/)
})

test('parseLoginBlob extracts cookies from a Copy all as cURL block', () => {
  const blob = [
    "curl 'https://api.capy.ai/app/me'",
    "  -H 'accept: */*'",
    "  -H 'cookie: __client=abc.def.ghi; __session=xyz.123.456'",
    "  -H 'origin: capy://app'",
  ].join('\n')
  const parsed = parseLoginBlob(blob)
  assert.match(parsed, /__client=abc\.def\.ghi/)
  assert.match(parsed, /__session=xyz\.123\.456/)
})

test('parseLoginBlob extracts cookies from a -b flag', () => {
  const blob = "curl https://api.capy.ai/app/me -b '__client=a.b.c; __session=x.y.z'"
  const parsed = parseLoginBlob(blob)
  assert.match(parsed, /__client=a\.b\.c/)
  assert.match(parsed, /__session=x\.y\.z/)
})

test('parseLoginBlob accepts Cookie-Editor JSON', () => {
  const json = JSON.stringify([{ name: '__client', value: 'a.b.c' }, { name: '__session', value: 'x.y.z' }])
  const parsed = parseLoginBlob(json)
  assert.match(parsed, /__client=a\.b\.c/)
  assert.match(parsed, /__session=x\.y\.z/)
})

test('parseLoginBlob accepts cookies.txt', () => {
  const txt = [
    '# Netscape HTTP Cookie File',
    '#HttpOnly_capy.ai\tTRUE\t/\tFALSE\t0\t__session\txyz.123.456',
    'clerk.capy.ai\tTRUE\t/\tFALSE\t0\t__client\tabc.def.ghi',
  ].join('\n')
  const parsed = parseLoginBlob(txt)
  assert.match(parsed, /__session=xyz\.123\.456/)
  assert.match(parsed, /__client=abc\.def\.ghi/)
})

test('credentialOf returns client JWT and session id from clerk_active_context', () => {
  const header = Buffer.from(JSON.stringify({ alg: 'none', typ: 'JWT' })).toString('base64url')
  const payload = Buffer.from(JSON.stringify({ sub: 'user_1' })).toString('base64url')
  const cookie = `__client=${header}.${payload}.sig; clerk_active_context=session_1:extra`
  assert.deepEqual(credentialOf(cookie), { clientJwt: `${header}.${payload}.sig`, sessionId: 'session_1' })
})

test('credentialOf reads the sid from a __session JWT when clerk_active_context is absent', () => {
  // A minimal JWT whose payload carries sid.
  const header = Buffer.from(JSON.stringify({ alg: 'none', typ: 'JWT' })).toString('base64url')
  const payload = Buffer.from(JSON.stringify({ sid: 'session_9' })).toString('base64url')
  const cookie = `__client=${header}.${payload}.sig; __session=${header}.${payload}.sig`
  const result = credentialOf(cookie)
  assert.equal(result.clientJwt.startsWith(`${header}.`), true)
  assert.equal(result.sessionId, 'session_9')
})

test('credentialOf refuses a cookie without __client and explains where to find it', () => {
  const cookie = '__session=xyz.123.456; clerk_active_context=sid_1:other'
  assert.throws(() => credentialOf(cookie), (error: unknown) => {
    assert.ok(error instanceof CapyError)
    assert.equal(error.code, 'credential_invalid')
    assert.match(error.message, /__client/)
    return true
  })
})

test('credentialOf refuses a __client that is not a JWT', () => {
  const cookie = '__client=not-a-jwt; __session=x.y.z'
  assert.throws(() => credentialOf(cookie), (error: unknown) => {
    assert.ok(error instanceof CapyError)
    assert.match(error.message, /不是有效 JWT/)
    return true
  })
})

test('credentialOf falls back to the sessionId cookie and opaque session values', () => {
  const header = Buffer.from(JSON.stringify({ alg: 'none' })).toString('base64url')
  const payload = Buffer.from(JSON.stringify({})).toString('base64url')
  const cookie = `__client=${header}.${payload}.sig; sessionId=session_7`
  assert.deepEqual(credentialOf(cookie), { clientJwt: `${header}.${payload}.sig`, sessionId: 'session_7' })

  const opaque = `__client=${header}.${payload}.sig; __session=opaque-value`
  assert.deepEqual(credentialOf(opaque), { clientJwt: `${header}.${payload}.sig`, sessionId: 'opaque-value' })
})

test('pairsOf handles duplicate names and JSON object forms', () => {
  const pairs = pairsOf('__client=a; __client=b; x=1')
  assert.deepEqual(pairs, [['__client', 'a'], ['__client', 'b'], ['x', '1']])
})

test('fetchModels keeps ads models and multiplier-0 models, in stable order', async () => {
  const { fetchModels } = await import('./login.ts')
  const catalog = [
    // multiplier 0 (pricing 0/0)
    { id: 'particle/particle-1', name: 'Particle-1', pricing: { input: 0, output: 0 } },
    // paid (has a multiplier) -> excluded
    { id: 'anthropic/claude-opus', name: 'Opus', pricing: { input: 5, output: 25 } },
    // ads-supported free (ads === true)
    { id: 'zai/glm-5.3-flash-ads', name: 'GLM ads', pricing: { input: 0.15, output: 0.5 }, ads: true },
    // unavailable ads -> excluded
    { id: 'zai/glm-4.0-ads', name: 'Old ads', pricing: { input: 0, output: 0 }, ads: true, unavailable: true },
    // byok -> excluded
    { id: 'openai/gpt-x', name: 'GPT own-key', pricing: { input: 0, output: 0 }, byok: true },
  ]
  const prev = globalThis.fetch
  // @ts-expect-error test stub
  globalThis.fetch = async () => ({ ok: true, status: 200, json: async () => catalog, text: async () => '' })
  try {
    const rows = await fetchModels('jwt', 'capy_key')
    const ids = rows.map((r) => r.id)
    assert.deepEqual(ids, ['deepseek/deepseek-v4.1-flash-ads', 'particle/particle-1', 'zai/glm-5.3-flash-ads'], 'ads + multiplier-0 free models, sorted by id')
    assert.ok(!ids.includes('anthropic/claude-opus'), 'paid model excluded')
    assert.ok(!ids.includes('zai/glm-4.0-ads'), 'unavailable ads excluded')
    assert.ok(!ids.includes('openai/gpt-x'), 'byok model excluded')
    const again = await fetchModels('jwt', 'capy_key')
    assert.deepEqual(again.map((r) => r.id), ids, 'stable order across reads')
  } finally {
    globalThis.fetch = prev
  }
})
