// Tunnel frame protocol tests: hello/ready/ping-pong and machine RPC
// (open -> binary -> close -> response), driven through a fake WebSocket
// that plays the Capy cloud side.
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { assert, test } from 'orca/testing'
import { CapyDevice } from './device.ts'

/** Starts ensure(), drives the fake socket through open + session-config, and resolves when ready. */
async function ready(device: CapyDevice): Promise<FakeWebSocket> {
  const promise = device.ensure(5_000)
  const ws = FakeWebSocket.last!
  ws.open()
  ws.control({ type: 'session-config', orgId: 'org_1' })
  await promise
  return ws
}


interface RecordedFrame {
  type: string
  payload: Record<string, unknown>
  binary?: Buffer
}

/** Minimal stand-in for the global WebSocket, scripted by the test. */
class FakeWebSocket {
  static last: FakeWebSocket | null = null
  readonly sentText: RecordedFrame[] = []
  readonly sentBinary: Buffer[] = []
  readyState = 0
  binaryType = 'nodebuffer'
  listeners = new Map<string, ((event: unknown) => void)[]>()
  closed = false
  constructor(public readonly url: string, public readonly init?: unknown) {
    FakeWebSocket.last = this
  }
  addEventListener(type: string, handler: (event: unknown) => void): void {
    const list = this.listeners.get(type) ?? []
    list.push(handler)
    this.listeners.set(type, list)
  }
  private fire(type: string, event: unknown): void {
    for (const handler of this.listeners.get(type) ?? []) handler(event)
  }
  send(data: string | ArrayBuffer): void {
    if (typeof data === 'string') {
      this.sentText.push({ type: 'text', payload: JSON.parse(data) })
    } else {
      this.sentBinary.push(Buffer.from(data))
    }
  }
  open(): void {
    this.readyState = 1
    this.fire('open', {})
  }
  control(frame: Record<string, unknown>): void {
    this.fire('message', { data: JSON.stringify(frame) })
  }
  binary(streamId: number, body: Buffer): void {
    const frame = Buffer.alloc(4 + body.length)
    frame.writeUInt32BE(streamId >>> 0, 0)
    body.copy(frame, 4)
    this.fire('message', { data: frame.buffer.slice(frame.byteOffset, frame.byteOffset + frame.byteLength) })
  }
  close(code = 1000, reason = ''): void {
    this.closed = true
    this.readyState = 3
    this.fire('close', { code, reason })
  }
}

function tempRoot(): string {
  return fs.mkdtempSync(path.join(os.tmpdir(), 'capy-tunnel-'))
}

function credential() {
  return { orgId: 'org_1', deviceId: 'device_1', name: 'test-machine', token: 'capyd_test' }
}

function makeDevice(capability: 'off' | 'files' | 'full' = 'full', worktreeBase?: string) {
  const events: string[] = []
  const activity: Array<{ handler: string; ok: boolean }> = []
  const device = new CapyDevice({
    credential: credential(),
    worktreeBase: worktreeBase ?? tempRoot(),
    capability,
    webSocketImpl: FakeWebSocket as unknown as typeof WebSocket,
    callbacks: {
      onStatus: (state, detail) => events.push(`${state}${detail ? `:${detail}` : ''}`),
      onActivity: (entry) => activity.push({ handler: entry.handler, ok: entry.ok }),
      onLog: () => {},
    },
  })
  return { device, events, activity }
}

test('hello carries the device identity, session-config triggers ready, ping is answered', async () => {
  const { device, events } = makeDevice()
  const ws = await ready(device)

  const hello = ws.sentText.find((frame) => frame.payload.type === 'hello')
  assert.ok(hello)
  assert.equal(hello!.payload.deviceId, 'device_1')
  assert.equal(hello!.payload.hostname, 'test-machine')
  assert.equal(hello!.payload.contractVersion, 2)
  assert.equal(hello!.payload.os, process.platform === 'darwin' ? 'darwin' : 'linux')

  assert.deepEqual(events, ['connected'])

  ws.control({ type: 'ping' })
  assert.ok(ws.sentText.some((frame) => frame.payload.type === 'pong'))

  device.close()
})

test('an org mismatch in session-config rejects instead of going ready', async () => {
  const { device } = makeDevice()
  const promise = device.ensure(5_000)
  const ws = FakeWebSocket.last!
  ws.open()
  ws.control({ type: 'session-config', orgId: 'org_other' })
  await assert.rejects(promise, /组织/)
  device.close()
})

test('a machine RPC runs bash locally and answers response/binary/close', async () => {
  const base = tempRoot()
  const { device, activity } = makeDevice('full', base)
  const ws = await ready(device)

  ws.control({ type: 'open', streamId: 7, kind: 'invoke', method: 'POST', path: '/v1/invocations?wait=25000', headers: { 'content-length': '2' } })
  ws.binary(7, Buffer.from('{}'))
  ws.control({ type: 'close', streamId: 7 })

  await new Promise((resolve) => setTimeout(resolve, 50))

  // A real bash invocation: handler + params, as the cloud sends it.
  ws.control({ type: 'open', streamId: 8, path: '/v1/invocations', headers: { 'content-length': '74' } })
  const bashBody = JSON.stringify({ invocationId: 'i1', handler: 'bash', params: { command: 'echo hello-capy', timeoutSeconds: 30 } })
  ws.binary(8, Buffer.from(bashBody))
  ws.control({ type: 'close', streamId: 8 })

  await new Promise((resolve) => setTimeout(resolve, 50))

  const response = ws.sentText.find((frame) => frame.payload.type === 'response' && frame.payload.streamId === 8)
  assert.ok(response)
  assert.equal(response!.payload.status, 200)

  const binary = ws.sentBinary.find((frame) => {
    if (frame.length < 4) return false
    return frame.readUInt32BE(0) === 8
  })
  assert.ok(binary)
  const body = JSON.parse(binary!.subarray(4).toString('utf8')) as { status: string; result: { stdout: string } }
  assert.equal(body.status, 'succeeded')
  assert.equal(body.result.stdout.trim(), 'hello-capy')

  const close = ws.sentText.find((frame) => frame.payload.type === 'close' && frame.payload.streamId === 7)
  assert.ok(close)
  assert.deepEqual(activity, [{ handler: '/v1/invocations?wait=25000', ok: false }, { handler: 'bash', ok: true }])

  device.close()
})

test('capability off answers machine RPC with MachineServer.Unavailable', async () => {
  const base = tempRoot()
  const { device, activity } = makeDevice('off', base)
  const ws = await ready(device)

  ws.control({ type: 'open', streamId: 1, path: '/v1/invocations', headers: { 'content-length': '2' } })
  ws.binary(1, Buffer.from('{}'))
  ws.control({ type: 'close', streamId: 1 })

  await new Promise((resolve) => setTimeout(resolve, 30))

  const binary = ws.sentBinary.find((frame) => frame.length > 4 && frame.readUInt32BE(0) === 1)
  assert.ok(binary)
  const body = JSON.parse(binary!.subarray(4).toString('utf8')) as { status: string; error: { code: string } }
  assert.equal(body.status, 'failed')
  assert.equal(body.error.code, 'MachineServer.Unavailable')

  device.close()
})

test('worktree_ensure binds the jam root, and later RPCs in that jam run there', async () => {
  const base = tempRoot()
  const { device } = makeDevice('full', base)
  const ws = await ready(device)

  // RPC 1: worktree_ensure for jam j1 -> creates jam_1 inside base.
  ws.control({
    type: 'open', streamId: 1, path: '/v1/invocations',
    headers: { 'content-length': '58', 'x-capy-jam-id': 'j1' },
  })
  const ensureBody = JSON.stringify({ invocationId: 'i1', handler: 'worktree_ensure', params: { root: 'jam_1', checkouts: [] } })
  ws.binary(1, Buffer.from(ensureBody))
  ws.control({ type: 'close', streamId: 1 })

  await new Promise((resolve) => setTimeout(resolve, 30))
  assert.equal(fs.existsSync(path.join(base, 'jam_1')), true)

  // RPC 2: bash in the same jam runs with cwd = jam root.
  ws.control({
    type: 'open', streamId: 2, path: '/v1/invocations',
    headers: { 'content-length': '42', 'x-capy-jam-id': 'j1' },
  })
  const bashBody = JSON.stringify({ invocationId: 'i2', handler: 'bash', params: { command: 'pwd', timeoutSeconds: 30 } })
  ws.binary(2, Buffer.from(bashBody))
  ws.control({ type: 'close', streamId: 2 })

  await new Promise((resolve) => setTimeout(resolve, 50))
  const binary = ws.sentBinary.filter((frame) => frame.length > 4).find((frame) => frame.readUInt32BE(0) === 2)
  assert.ok(binary)
  const body = JSON.parse(binary!.subarray(4).toString('utf8')) as { status: string; result: { stdout: string } }
  assert.equal(body.status, 'succeeded')
  assert.equal(body.result.stdout.trim(), fs.realpathSync(path.join(base, 'jam_1')))

  device.close()
})
