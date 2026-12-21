// Capy device tunnel client, ported from the upstream headless device
// (baiz329/magpie-capy-server src/adapters/capy/device-tunnel.ts, class
// HeadlessDevice). Runs inside the Orca plugin worker (Node 22+ has a global
// WebSocket), connects to the Capy cloud tunnel with the capyd_ token, and
// answers machine RPC frames by executing locally — exactly like the Capy
// desktop app, but headless.
import type { DeviceCredential, TunnelFrame } from './types.ts'
import { dispatcherFor, type ProxySetting } from './proxy.ts'
import {
  CONTRACT_VERSION,
  DEVICE_TUNNEL,
  MAX_CONCURRENT_STREAMS,
  MAX_STREAM_BYTES,
  REJECT_CLOSE_CODES,
  REJECT_REASON_RE,
  STREAM_IDLE_TIMEOUT_MS,
} from './endpoints.ts'
import { JamRootRegistry, jamIdOf, resolveMachineRoot } from './machine-path.ts'
import { machineResult, ok, fail } from './machine-handlers.ts'
import type { MachineOutcome } from './machine-handlers.ts'

interface StreamState {
  readonly streamId: number
  readonly path: string
  readonly headers: Record<string, string>
  readonly chunks: Uint8Array[]
  bytes: number
  timer: ReturnType<typeof setTimeout> | null
}

export interface DeviceCallbacks {
  /** State change: connected / connecting / offline / rejected. */
  onStatus(state: 'connected' | 'connecting' | 'offline' | 'rejected', detail?: string): void
  /** One answered machine RPC. */
  onActivity(entry: { handler: string; command: string; ok: boolean; durationMs: number; detail?: string }): void
  /** One line for the panel/log. */
  onLog(message: string): void
}

export interface DeviceOptions {
  readonly credential: DeviceCredential
  readonly worktreeBase: string
  readonly capability: 'off' | 'files' | 'full'
  readonly callbacks: DeviceCallbacks
  /** Optional per-account proxy; when set, the tunnel WSS goes through it. */
  readonly proxy?: ProxySetting
  /** Test injection; defaults to the global WebSocket (Node 22+). */
  readonly webSocketImpl?: typeof WebSocket
}

function headerValue(headers: Record<string, string>, name: string): string {
  const wanted = name.toLowerCase()
  for (const [key, value] of Object.entries(headers)) {
    if (key.toLowerCase() === wanted) return String(value)
  }
  return ''
}

function encodeDataFrame(streamId: number, body: Buffer): Buffer {
  const frame = Buffer.alloc(4 + body.length)
  frame.writeUInt32BE(streamId >>> 0, 0)
  body.copy(frame, 4)
  return frame
}

function decodeDataFrame(bytes: Uint8Array): { streamId: number; body: Uint8Array } | null {
  if (bytes.length < 4) return null
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength)
  return { streamId: view.getUint32(0), body: bytes.subarray(4) }
}

function deviceOs(): string {
  if (process.platform === 'win32') return 'win32'
  if (process.platform === 'darwin') return 'darwin'
  return 'linux'
}

function deviceArch(): string {
  return process.arch === 'arm64' ? 'arm64' : 'x86_64'
}

/**
 * One Capy device connection. Owns a single WebSocket, reconnects with
 * backoff after unexpected closes, and never touches state belonging to a
 * newer connection (generation guard, like the upstream implementation).
 */
export class CapyDevice {
  private readonly credential: DeviceCredential
  private readonly worktreeBase: string
  private readonly capability: 'off' | 'files' | 'full'
  private readonly callbacks: DeviceCallbacks
  private readonly WebSocketImpl: typeof WebSocket
  private readonly dispatcher: unknown

  private ws: WebSocket | null = null
  private ready = false
  private connecting: Promise<void> | null = null
  private readyResolve: (() => void) | null = null
  private readyReject: ((error: Error) => void) | null = null
  private readonly streams = new Map<number, StreamState>()
  private readonly roots = new JamRootRegistry()
  private generation = 0
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null
  private stopping = false

  constructor(options: DeviceOptions) {
    this.credential = options.credential
    this.worktreeBase = options.worktreeBase
    this.capability = options.capability
    this.callbacks = options.callbacks
    this.dispatcher = dispatcherFor(options.proxy)
    const Impl = options.webSocketImpl ?? (globalThis as { WebSocket?: typeof WebSocket }).WebSocket
    if (typeof Impl !== 'function') {
      throw new Error('当前运行时没有 WebSocket（需要 Node 22+）')
    }
    this.WebSocketImpl = Impl
  }

  get info(): { id: string; name: string; connected: boolean } {
    return { id: this.credential.deviceId, name: this.credential.name, connected: this.ready }
  }

  /** Connect (or reuse) the tunnel and wait until it is ready. */
  async ensure(timeoutMs = 15_000): Promise<void> {
    if (this.ready && this.ws?.readyState === 1) return
    if (this.connecting) return await this.connecting
    this.connecting = this.connect(timeoutMs)
    try {
      await this.connecting
    } finally {
      this.connecting = null
    }
  }

  close(): void {
    this.stopping = true
    this.ready = false
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }
    try { this.ws?.close(1000, 'capy device closed') } catch {}
    this.ws = null
  }

  private async connect(timeoutMs: number): Promise<void> {
    this.ready = false
    // Close the old socket before building a new one so old callbacks cannot touch the new connection.
    const old = this.ws
    if (old) {
      try { old.close(1000, 'capy device reconnect') } catch {}
      this.ws = null
    }
    let ws: WebSocket
    const generation = ++this.generation
    try {
      ws = new this.WebSocketImpl(DEVICE_TUNNEL, {
        headers: { authorization: `Bearer ${this.credential.token}` },
        ...(this.dispatcher ? { dispatcher: this.dispatcher } : {}),
      } as unknown as string[])
    } catch (error) {
      throw this.tunnelError(error, '连接 Capy 设备隧道失败')
    }
    this.ws = ws
    ws.binaryType = 'arraybuffer'
    const ready = new Promise<void>((resolve, reject) => {
      this.readyResolve = resolve
      this.readyReject = reject
    })
    const timer = setTimeout(() => {
      if (this.ws !== ws || generation !== this.generation) return
      const failure = new Error(`连接 Capy 设备隧道超时（${Math.round(timeoutMs / 1000)}s）`)
      ;(failure as Error & { code?: string }).code = 'device_connect_timeout'
      this.readyReject?.(failure)
      try { ws.close(4000, 'ready timeout') } catch {}
    }, Math.max(3000, timeoutMs))
    timer.unref?.()

    ws.addEventListener('open', () => {
      if (this.ws !== ws || generation !== this.generation) return
      this.send({
        type: 'hello',
        contractVersion: CONTRACT_VERSION,
        deviceId: this.credential.deviceId,
        // The same name as at pairing time, or the server sees a mismatched machine name.
        hostname: this.credential.name,
        os: deviceOs(),
        workspaces: [],
        worktreeBase: this.worktreeBase,
        clientVersion: 'orca-capy 1.0',
      })
    })
    ws.addEventListener('message', (event) => {
      if (this.ws !== ws || generation !== this.generation) return
      this.onMessage(event)
    })
    ws.addEventListener('close', (event) => {
      if (this.ws !== ws || generation !== this.generation) return
      this.ready = false
      this.ws = null
      clearTimeout(timer)
      if (this.readyResolve === null) {
        this.scheduleReconnect()
        return
      }
      const reason = String(event.reason || '')
      const rejected = [4001, 4003, 4401, 4403].includes(Number(event.code))
        || REJECT_REASON_RE.test(reason)
      const failure = new Error(`Capy 设备隧道已关闭（${event.code}${reason ? `：${reason}` : ''}）`)
      ;(failure as Error & { code?: string }).code = rejected ? 'device_token_rejected' : 'device_connect_failed'
      this.readyReject?.(failure)
      if (!rejected) this.scheduleReconnect()
    })
    ws.addEventListener('error', () => {
      if (this.ws !== ws || generation !== this.generation) return
      const failure = new Error('Capy 设备隧道连接失败')
      ;(failure as Error & { code?: string }).code = 'device_connect_failed'
      this.readyReject?.(failure)
    })

    try {
      await ready
    } finally {
      clearTimeout(timer)
      this.readyResolve = null
      this.readyReject = null
    }
    this.ready = true
    this.callbacks.onStatus('connected')
  }

  /** Reconnect after an unexpected close; a rejected token stops the client instead. */
  private scheduleReconnect(): void {
    if (this.stopping || this.reconnectTimer) return
    const delay = 2_000
    this.callbacks.onStatus('connecting', `隧道断开，${delay / 1000}s 后重连`)
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null
      if (this.stopping) return
      void this.connect(15_000).catch((error) => {
        const code = (error as Error & { code?: string } | null)?.code
        if (code === 'device_token_rejected') {
          this.callbacks.onStatus('rejected', '设备令牌被 Capy 拒绝，请重新配对设备')
          return
        }
        this.callbacks.onStatus('offline', error instanceof Error ? error.message : String(error))
        this.scheduleReconnect()
      })
    }, delay)
    this.reconnectTimer.unref?.()
  }

  private send(frame: Record<string, unknown>): boolean {
    if (!this.ws || this.ws.readyState !== 1) return false
    try {
      this.ws.send(JSON.stringify(frame))
      return true
    } catch {
      return false
    }
  }

  private sendBinary(bytes: Buffer): void {
    if (!this.ws || this.ws.readyState !== 1) return
    try { this.ws.send(bytes) } catch {}
  }

  private onMessage(event: MessageEvent): void {
    if (typeof event.data === 'string') {
      this.onControl(event.data)
      return
    }
    const raw = event.data instanceof ArrayBuffer
      ? new Uint8Array(event.data)
      : ArrayBuffer.isView(event.data)
        ? new Uint8Array(event.data.buffer, event.data.byteOffset, event.data.byteLength)
        : null
    if (!raw) return
    const frame = decodeDataFrame(raw)
    if (!frame) return
    const stream = this.streams.get(frame.streamId)
    if (!stream) return
    stream.chunks.push(frame.body)
    stream.bytes += frame.body.length
    if (stream.bytes > MAX_STREAM_BYTES) {
      this.dropStream(stream, 'MachineServer.Refused', `请求体超过 ${Math.round(MAX_STREAM_BYTES / (1024 * 1024))} MB 上限`)
      return
    }
    const length = Number(headerValue(stream.headers, 'content-length') || 0)
    // Without content-length, the first frame must not start the run: wait for the close frame.
    if (length > 0 && stream.bytes >= length) this.runStream(stream)
  }

  private onControl(text: string): void {
    let frame: TunnelFrame
    try { frame = JSON.parse(text) as TunnelFrame } catch { return }
    const type = String(frame.type ?? '')
    if (type === 'ping') {
      this.send({ type: 'pong' })
      return
    }
    if (type === 'session-config') {
      const frameOrgId = typeof frame.orgId === 'string' ? frame.orgId.trim() : ''
      if (frameOrgId && frameOrgId !== this.credential.orgId) {
        const failure = new Error(`Capy 隧道下发的组织（${frameOrgId}）与配对组织（${this.credential.orgId}）不一致`)
        ;(failure as Error & { code?: string }).code = 'device_pair_failed'
        this.readyReject?.(failure)
        try { this.ws?.close(4003, 'org mismatch') } catch {}
        return
      }
      this.send({ type: 'workspaces-changed', workspaces: [] })
      this.send({ type: 'ready' })
      this.readyResolve?.()
      return
    }
    if (type === 'open') {
      const streamId = Number(frame.streamId)
      if (!Number.isInteger(streamId)) return
      if (this.streams.size >= MAX_CONCURRENT_STREAMS) {
        this.respond(streamId, 200, fail(
          'MachineServer.Refused',
          `并发流超过 ${MAX_CONCURRENT_STREAMS} 上限`,
        ))
        return
      }
      const stream: StreamState = {
        streamId,
        path: String(frame.path ?? ''),
        headers: (frame.headers && typeof frame.headers === 'object'
          ? frame.headers as Record<string, string>
          : {}),
        chunks: [],
        bytes: 0,
        timer: null,
      }
      stream.timer = setTimeout(() => {
        const current = this.streams.get(streamId)
        if (current === stream) {
          this.dropStream(stream, 'MachineServer.Timeout', '60s 内没有收到完整请求体')
        }
      }, STREAM_IDLE_TIMEOUT_MS)
      stream.timer.unref?.()
      this.streams.set(streamId, stream)
      return
    }
    if (type === 'close') {
      const streamId = Number(frame.streamId)
      const stream = this.streams.get(streamId)
      if (stream) this.runStream(stream)
    }
  }

  private releaseStream(stream: StreamState): void {
    if (stream.timer) {
      clearTimeout(stream.timer)
      stream.timer = null
    }
    this.streams.delete(stream.streamId)
  }

  private dropStream(stream: StreamState, code: string, message: string): void {
    this.releaseStream(stream)
    this.respond(stream.streamId, 200, fail(code, message))
  }

  private runStream(stream: StreamState): void {
    this.releaseStream(stream)
    void this.handleStream(stream).catch((error) => {
      this.respond(stream.streamId, 200, {
        status: 'failed',
        error: { code: 'MachineServer.Internal', message: error instanceof Error ? error.message : String(error) },
      })
    })
  }

  private async handleStream(stream: StreamState): Promise<void> {
    const body = stream.chunks.length > 0
      ? Buffer.concat(stream.chunks as Buffer[], stream.bytes)
      : Buffer.alloc(0)
    let payload: unknown = null
    try { payload = body.length > 0 ? JSON.parse(body.toString('utf8')) : null } catch {}
    const record = payload && typeof payload === 'object' ? payload as Record<string, unknown> : {}
    const startedAt = Date.now()
    let result: MachineOutcome
    if (stream.path.startsWith('/v1/git/capture')) {
      // Placeholder: README marks it unimplemented; return an empty list, not a fake success.
      result = ok({ repos: [] })
    } else if (stream.path.startsWith('/v1/invocations')) {
      const handler = String(record.handler ?? '')
      const params = record.params && typeof record.params === 'object'
        ? record.params as Record<string, unknown>
        : {}
      const root = resolveMachineRoot(stream.headers, this.worktreeBase, this.roots)
      result = await machineResult(handler, params, {
        base: this.worktreeBase,
        root,
        capability: this.capability,
        now: () => Date.now(),
        audit: (entry) => this.callbacks.onActivity({
          handler: entry.handler,
          command: entry.command,
          ok: true,
          durationMs: entry.durationMs,
        }),
      })
      if (handler === 'worktree_ensure' && result.status === 'succeeded') {
        const created = (result.result as { root?: unknown } | null)?.root
        const jamId = jamIdOf(stream.headers)
        if (jamId && typeof created === 'string' && created) this.roots.set(jamId, created)
      }
    } else {
      result = fail('MachineServer.Unavailable', `未实现的路径 ${stream.path}`)
    }
    if (result.status === 'failed') {
      this.callbacks.onActivity({
        handler: String(record.handler ?? stream.path),
        command: '',
        ok: false,
        durationMs: Date.now() - startedAt,
        detail: `${result.error.code}: ${result.error.message}`,
      })
    }
    this.respond(stream.streamId, 200, result)
  }

  private respond(streamId: number, status: number, payload: unknown): void {
    const body = Buffer.from(JSON.stringify(payload))
    this.send({
      type: 'response',
      streamId,
      status,
      headers: {
        'content-type': 'application/json',
        'content-length': String(body.length),
      },
    })
    this.sendBinary(encodeDataFrame(streamId, body))
    this.send({ type: 'close', streamId })
  }

  private tunnelError(error: unknown, prefix: string): Error {
    const message = `${prefix}：${error instanceof Error ? error.message : String(error)}`
    const failure = new Error(message, { cause: error })
    ;(failure as Error & { code?: string }).code = /40[13]|unauthor|forbidden/iu.test(message)
      ? 'device_token_rejected'
      : 'device_connect_failed'
    return failure
  }
}

export { REJECT_CLOSE_CODES }
