// End-to-end test for the chat runtime against a mock Capy App API + public SSE.
// Run with: node test-chat.ts
import http from 'node:http'

const server = http.createServer((req, res) => {
  const url = req.url ?? ''
  const method = req.method ?? 'GET'
  const json = (code: number, body: unknown) => {
    res.writeHead(code, { 'content-type': 'application/json' })
    res.end(JSON.stringify(body))
  }

  // POST /app/orgs/{org}/jams -> the mock picks the thread from the org segment.
  const jamCreate = /\/orgs\/([^/]+)\/jams$/.exec(url)
  if (method === 'POST' && jamCreate) {
    json(201, {
      id: `thread_${jamCreate[1]}`,
      primaryMachine: { kind: 'device', machineId: 'machine_1', name: 'm' },
    })
    return
  }

  const jamEvents = /\/jams\/(thread_[a-z_]+)\/events/.exec(url)
  if (method === 'GET' && jamEvents) {
    json(200, {
      items: [{ kind: 'error', payload: { code: 'region_unsupported', message: 'free version only in US' } }],
    })
    return
  }

  const jamGet = /\/jams\/(thread_[a-z_]+)$/.exec(url)
  if (method === 'GET' && jamGet) {
    json(200, jamGet[1] === 'thread_failed' ? { status: 'failed' } : { status: 'ok', ask: null })
    return
  }

  const stream = /\/threads\/(thread_[a-z_]+)\/stream/.exec(url)
  if (method === 'GET' && stream) {
    const id = stream[1]
    res.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache' })
    if (id === 'thread_ok') {
      res.write('event: assistant\ndata: {"callId":"c1","text":"Hello"}\n\n')
      res.write('event: assistant\ndata: {"callId":"c1","text":"Hello, world"}\n\n')
      res.write('event: run\ndata: {"phase":"end"}\n\n')
      res.write('event: done\ndata: {}\n\n')
    } else if (id === 'thread_failed') {
      // Completes with no text: runTurn must query the jam and surface the real error.
      res.write('event: run\ndata: {"phase":"end"}\n\n')
      res.write('event: done\ndata: {}\n\n')
    } else {
      res.write('event: assistant\ndata: {"callId":"c1","text":"x"}\n\n')
      res.write('event: run\ndata: {"phase":"end"}\n\n')
    }
    res.end()
    return
  }

  json(404, { error: 'not found' })
})

await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
const address = server.address()
if (!address || typeof address === 'string') throw new Error('no port')
process.env.CAPY_APP = `http://127.0.0.1:${address.port}/app`
process.env.CAPY_PUBLIC = `http://127.0.0.1:${address.port}/api/v1`

const { runTurn, buildPrompt, sseEvents, ulid } = await import('../capy/src/chat.ts')

function assert(cond: boolean, message: string): void {
  if (!cond) { console.error(`FAIL: ${message}`); process.exit(1) }
  console.log(`ok: ${message}`)
}

const base = { jwt: 'test-jwt', deviceId: 'device_1', capyApiKey: 'capy_test', model: 'particle-1' }

// 1. Deltas aggregate; a prefix-snapshot frame only yields the new tail.
let text = ''
const result = await runTurn({ ...base, orgId: 'ok' }, [{ role: 'user', content: 'hi' }], (d) => { text += d })
assert(result.text === 'Hello, world', `stream aggregates deltas (got "${result.text}")`)
assert(text === 'Hello, world', 'onDelta receives the same text')

// 2. A jam that completes with no text surfaces the real error, not an empty success.
let failed = ''
try {
  await runTurn({ ...base, orgId: 'failed' }, [{ role: 'user', content: 'hi' }], () => {})
  failed = 'no-error'
} catch (error) {
  failed = error instanceof Error ? error.message : String(error)
}
assert(/region_unsupported|free version/.test(failed), `empty stream maps jam error to a readable failure (got "${failed}")`)

// 3. Prompt / SSE / ULID self-checks.
assert(buildPrompt([{ role: 'user', content: 'x' }]) === 'x', 'single user prompt verbatim')
assert(ulid().length === 26, 'ulid length')
assert(sseEvents('data: {"a":1}\n\n')[0]?.[0] === 'message', 'sse default event name')

server.close()
console.log('ALL PASS')
process.exit(0)