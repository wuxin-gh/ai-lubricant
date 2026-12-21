// ACP (Agent Client Protocol) server for the Capy agent CLI.
//
// Orca's chat-type agents (e.g. devin: `devin acp --process-model in-process`) speak
// newline-delimited JSON-RPC 2.0 over stdio. We answer the same handshake and, most
// importantly, return the model list Capy's cloud provides inside the `configOptions`
// of `session/new` — which is exactly where Orca reads a chat agent's model catalog
// (devin's spec: `modelDiscovery: {kind: 'session'}`). A `session/prompt` runs our
// existing Capy turn (createJam -> native SSE); SSE deltas become `agent_message_chunk`
// notifications so Orca renders the reply in its native chat panel.
//
// The protocol layer (AcpProtocol) is transport- and network-free so it can be unit
// tested; `startAcp()` wires it to stdio and to the real Capy runtime.
//
// Methods implemented: initialize, session/new, session/load, session/prompt,
// session/set_config_option, session/set_mode, session/cancel, authenticate.
import path from 'node:path'
import { mintJwt, fetchModels, type ModelRow } from '../capy/src/login.ts'
import { runTurn, interruptJam, type ChatMessage, type TurnContext } from '../capy/src/chat.ts'
import { dispatcherFor } from '../capy/src/proxy.ts'
import { acpLog } from './acp-log.ts'
import {
  loadConfig,
  applyFlags,
  ensureCredentials,
  loadSessionRecord,
  saveSessionRecord,
  log,
  type Config,
  type Credentials,
} from './shared.ts'

export interface AcpContentBlock {
  type: string
  text?: string
}

interface JsonRpcRequest {
  jsonrpc: '2.0'
  id?: number | string | null
  method: string
  params?: Record<string, unknown>
}

interface AcpSelectOption {
  value: string
  name: string
  description?: string
}

export interface AcpConfigOption {
  id: string
  name: string
  description?: string
  category?: string
  type: 'select'
  currentValue: string
  options: AcpSelectOption[]
}

export interface SessionState {
  id: string
  cwd: string
  model: string
  mode: string
  history: ChatMessage[]
  cancelled: boolean
  threadId: string | null
}

interface AcpMode {
  id: string
  name: string
  description?: string
}

/** ACP `modes.availableModes` use `id`; `configOptions[].options` use `value`. */
const MODES: AcpMode[] = [
  { id: 'ask', name: 'Ask', description: '只回答问题，不改代码' },
  { id: 'code', name: 'Code', description: '读写代码并执行 Capy 下发的指令' },
]

/**
 * Stable default free model. `models` is already filtered to free, usable rows; we
 * prefer particle-1 then fall back to the first in sorted order, so the picker does not
 * reshuffle between loads.
 */
function pickDefaultModel(models: ModelRow[]): string {
  return (
    models.find((row) => row.id === 'particle/particle-1')?.id
    || models[0]?.id
    || '__unconfigured__'
  )
}

/**
 * Only reuse a bound Capy jam when the workspace (cwd) still matches. A jam's context is
 * tied to its workspace; reviving the same sessionId under a different cwd must start a
 * fresh jam instead of appending to an unrelated conversation.
 */
function sameWorkspace(threadId: string | null | undefined, savedCwd: string | undefined, requestedCwd: string | undefined): boolean {
  if (!threadId) return false
  if (!savedCwd || !requestedCwd) return true
  return savedCwd === requestedCwd
}

/** The HTTP/SSE side of the protocol, injected so the JSON-RPC layer stays testable. */
export interface AcpRuntime {
  /** Model catalog (Capy cloud) surfaced to Orca's model picker. */
  models: () => ModelRow[]
  /** Run one prompt for a session; deltas go out through notify. Returns the stop reason. */
  runPrompt: (session: SessionState, text: string, notify: (delta: string) => void) => Promise<'end_turn' | 'cancelled'>
  /** Interrupt the in-flight thread (session/cancel). */
  cancel: (session: SessionState) => void
}

/** Pure newline-delimited JSON-RPC 2.0 protocol handler. */
export class AcpProtocol {
  private readonly runtime: AcpRuntime
  private readonly write: (value: unknown) => void
  private readonly sessions = new Map<string, SessionState>()
  private defaultModel: string
  private sessionCounter = 0
  /** Optional trace sink for tests/diagnostics: (kind, detail). */
  private readonly trace: (kind: string, detail?: unknown) => void

  constructor(
    runtime: AcpRuntime,
    write: (value: unknown) => void,
    defaultModel = '',
    trace: (kind: string, detail?: unknown) => void = () => {},
  ) {
    this.runtime = runtime
    this.write = write
    this.defaultModel = defaultModel
    this.trace = trace
  }

  /** One NDJSON line in (ignores blank/malformed input). */
  onLine(line: string): void {
    const text = line.trim()
    if (!text) return
    let msg: JsonRpcRequest
    try {
      msg = JSON.parse(text) as JsonRpcRequest
    } catch {
      this.trace('bad-json', text.slice(0, 200))
      return
    }
    if (!msg || typeof msg.method !== 'string') return
    this.trace('<-', { id: msg.id, method: msg.method, params: msg.params })
    void this.dispatch(msg).catch((error) => {
      const message = error instanceof Error ? error.message : String(error)
      this.trace('dispatch-error', { method: msg.method, message, stack: error instanceof Error ? error.stack : undefined })
      this.respondError(msg.id, -32603, message)
    })
  }

  private respond(id: number | string | null | undefined, result: unknown): void {
    if (id === undefined || id === null) return
    this.write({ jsonrpc: '2.0', id, result })
  }

  private respondError(id: number | string | null | undefined, code: number, message: string): void {
    if (id === undefined || id === null) return
    this.write({ jsonrpc: '2.0', id, error: { code, message } })
  }

  private notify(method: string, params: unknown): void {
    this.write({ jsonrpc: '2.0', method, params })
  }

  private async dispatch(msg: JsonRpcRequest): Promise<void> {
    const params = msg.params ?? {}
    switch (msg.method) {
      case 'initialize':
        this.respond(msg.id, this.onInitialize())
        break
      case 'session/new':
        this.respond(msg.id, this.onSessionNew(params))
        break
      case 'session/load':
      case 'session/resume':
        this.respond(msg.id, this.onSessionLoad(params))
        break
      case 'session/set_config_option':
        this.respond(msg.id, this.onSetConfigOption(params))
        break
      case 'session/set_model':
        this.respond(msg.id, this.onSetModel(params))
        break
      case 'session/set_mode':
        this.respond(msg.id, {})
        break
      case 'session/delete':
        this.respond(msg.id, this.onSessionDelete(params))
        break
      case 'session/prompt':
        this.respond(msg.id, await this.onPrompt(params))
        break
      case 'session/cancel':
        this.onCancel(params)
        this.respond(msg.id, {})
        break
      case 'authenticate':
        this.respond(msg.id, {})
        break
      default:
        this.respondError(msg.id, -32601, `Method not found: ${msg.method}`)
    }
  }

  private onInitialize(): unknown {
    return {
      protocolVersion: 1,
      agentCapabilities: {
        loadSession: true,
        promptCapabilities: { image: false, audio: false },
        // Orca's model discovery (session listing) requires the agent to advertise
        // sessionCapabilities.delete, or it aborts with "cannot delete a session, so it
        // lists its models only in chats" before ever sending session/new.
        sessionCapabilities: { delete: {} },
      },
      agentInfo: { name: 'capy-agent', version: '1.0.0' },
      authMethods: [],
    }
  }

  private buildConfigOptions(session: SessionState): AcpConfigOption[] {
    return [
      {
        id: 'mode',
        name: 'Mode',
        description: 'Capy 会话模式',
        category: 'mode',
        type: 'select',
        currentValue: session.mode,
        options: MODES.map((mode) => ({ value: mode.id, name: mode.name, description: mode.description })),
      },
      {
        id: 'model',
        name: 'Model',
        description: 'Capy 云端模型（仅免费）',
        category: 'model',
        type: 'select',
        currentValue: this.resolveCurrentModel(session.model),
        options: this.modelOptions(),
      },
    ]
  }

  /** Ensure the selected model is one of the offered options (else fall back). */
  private resolveCurrentModel(model: string): string {
    const offered = this.modelOptions()
    if (offered.some((opt) => opt.value === model)) return model
    return offered[0]?.value ?? '__unconfigured__'
  }

  /** Model option rows; empty catalog falls back to a placeholder so Orca never
   *  shows "models have not loaded" (models not loaded == empty model options). */
  private modelOptions(): AcpSelectOption[] {
    const rows = this.runtime.models().map((model) => ({ value: model.id, name: model.name || model.id }))
    if (rows.length > 0) return rows
    return [{ value: '__unconfigured__', name: 'Capy — 未登录（请先配账号）' }]
  }

  private newSession(cwd: string): SessionState {
    const models = this.runtime.models()
    const model = this.defaultModel
      || pickDefaultModel(models)
    const session: SessionState = {
      id: `capy-${++this.sessionCounter}-${crypto.randomUUID().slice(0, 8)}`,
      cwd,
      model,
      mode: 'code',
      history: [],
      cancelled: false,
      threadId: null,
    }
    this.sessions.set(session.id, session)
    return session
  }

  private onSessionNew(params: Record<string, unknown>): unknown {
    const cwd = typeof params.cwd === 'string' && params.cwd ? params.cwd : process.cwd()
    const session = this.newSession(cwd)
    return {
      sessionId: session.id,
      modes: {
        currentModeId: session.mode,
        availableModes: MODES.map((mode) => ({ id: mode.id, name: mode.name, description: mode.description })),
      },
      configOptions: this.buildConfigOptions(session),
    }
  }

  private onSessionLoad(params: Record<string, unknown>): unknown {
    const id = typeof params.sessionId === 'string' ? params.sessionId : ''
    const requestedCwd = typeof params.cwd === 'string' ? params.cwd : undefined
    const existing = id ? this.sessions.get(id) : undefined
    if (existing) {
      // Re-validate the workspace binding even for an in-memory session: a load under a
      // different cwd must not keep appending to an unrelated jam.
      if (requestedCwd && existing.cwd !== requestedCwd) {
        existing.threadId = null
        existing.history = []
        existing.cwd = requestedCwd
      }
      return { sessionId: id, configOptions: this.buildConfigOptions(existing) }
    }
    // `session/load` must RESUME the requested session id, not mint a new one: Orca keeps
    // using the original id for later set_config_option / prompt calls, so returning a
    // different id leaves its session dangling ("Devin couldn't start"). Revive it under
    // the requested id, restoring the persisted history/model when present.
    const persisted = id ? loadSessionRecord(id) : null
    const models = this.runtime.models()
    const fallbackModel = this.defaultModel
      || pickDefaultModel(models)
    const session: SessionState = {
      id: id || `capy-${++this.sessionCounter}-${crypto.randomUUID().slice(0, 8)}`,
      cwd: persisted?.cwd || (typeof params.cwd === 'string' ? params.cwd : process.cwd()),
      model: persisted?.model || fallbackModel,
      mode: persisted?.mode || 'code',
      history: (persisted?.history ?? []).map((m) => ({ role: m.role as ChatMessage['role'], content: m.content })),
      cancelled: false,
      threadId: sameWorkspace(persisted?.threadId, persisted?.cwd, typeof params.cwd === 'string' ? params.cwd : undefined) ? (persisted?.threadId ?? null) : null,
    }
    this.sessions.set(session.id, session)
    return { sessionId: session.id, configOptions: this.buildConfigOptions(session) }
  }

  /** Persist a session's conversation so a restarted ACP process resumes it via session/load. */
  private persist(session: SessionState): void {
    saveSessionRecord({
      id: session.id,
      cwd: session.cwd,
      model: session.model,
      mode: session.mode,
      history: session.history.map((m) => ({ role: m.role, content: m.content })),
      threadId: session.threadId,
    })
  }

  /** Look up a session, reviving it from disk (same id) when the process is fresh. */
  private sessionOrResume(id: string, cwd?: string): SessionState | undefined {
    if (!id) return undefined
    const existing = this.sessions.get(id)
    if (existing) return existing
    const persisted = loadSessionRecord(id)
    const models = this.runtime.models()
    const fallbackModel = this.defaultModel
      || pickDefaultModel(models)
    const session: SessionState = {
      id,
      cwd: persisted?.cwd || cwd || process.cwd(),
      model: persisted?.model || fallbackModel,
      mode: persisted?.mode || 'code',
      history: (persisted?.history ?? []).map((m) => ({ role: m.role as ChatMessage['role'], content: m.content })),
      cancelled: false,
      threadId: sameWorkspace(persisted?.threadId, persisted?.cwd, cwd)
        ? (persisted?.threadId ?? null)
        : null,
    }
    this.sessions.set(id, session)
    return session
  }

  private onSetConfigOption(params: Record<string, unknown>): unknown {
    const id = typeof params.sessionId === 'string' ? params.sessionId : ''
    const session = this.sessionOrResume(id, typeof params.cwd === 'string' ? params.cwd : undefined)
    const optionId = typeof params.configId === 'string' ? params.configId : ''
    const value = typeof params.value === 'string' ? params.value : ''
    if (session) {
      if (optionId === 'model' && value) {
        // Only accept a model that is currently offered (free & available). A stale pick
        // (e.g. a removed "ads" model) would otherwise leave currentValue pointing at a
        // non-existent option and the picker becomes unstable / a turn 400s.
        const offered = this.runtime.models().some((row) => row.id === value)
        if (offered) session.model = value
        else acpLog('set_config_option ignored unknown model', { requested: value })
      }
      if (optionId === 'mode' && value) session.mode = value
      this.persist(session)
    }
    return { configOptions: session ? this.buildConfigOptions(session) : [] }
  }

  private onSetModel(params: Record<string, unknown>): unknown {
    const id = typeof params.sessionId === 'string' ? params.sessionId : ''
    const session = this.sessionOrResume(id)
    const modelId = typeof params.modelId === 'string' ? params.modelId : ''
    if (session && modelId) {
      session.model = modelId
      this.persist(session)
    }
    return {}
  }

  private promptText(params: Record<string, unknown>): string {
    const blocks = Array.isArray(params.prompt) ? params.prompt as AcpContentBlock[] : []
    return blocks
      .filter((block) => block && block.type === 'text' && typeof block.text === 'string')
      .map((block) => block.text as string)
      .join('\n')
      .trim()
  }

  private async onPrompt(params: Record<string, unknown>): Promise<unknown> {
    const id = typeof params.sessionId === 'string' ? params.sessionId : ''
    // Revive from disk if this is a fresh process (Orca may spawn one per turn).
    const session = this.sessionOrResume(id, typeof params.cwd === 'string' ? params.cwd : undefined)
    if (!session) return { stopReason: 'cancelled' }
    const text = this.promptText(params)
    if (!text) return { stopReason: 'end_turn' }
    session.cancelled = false
    session.history.push({ role: 'user', content: text })
    this.persist(session)
    const notifyDelta = (delta: string): void => {
      this.notify('session/update', {
        sessionId: session.id,
        update: { sessionUpdate: 'agent_message_chunk', content: { type: 'text', text: delta } },
      })
    }
    try {
      const stopReason = await this.runtime.runPrompt(session, text, notifyDelta)
      this.persist(session)
      return { stopReason }
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error)
      notifyDelta(`\n[capy] 出错：${message}`)
      this.persist(session)
      return { stopReason: 'end_turn' }
    }
  }

  private onCancel(params: Record<string, unknown>): void {
    const id = typeof params.sessionId === 'string' ? params.sessionId : ''
    const session = this.sessions.get(id)
    if (!session) return
    session.cancelled = true
    this.runtime.cancel(session)
  }

  /** session/delete: forget the session (Orca deletes its listing session after reading models). */
  private onSessionDelete(params: Record<string, unknown>): unknown {
    const id = typeof params.sessionId === 'string' ? params.sessionId : ''
    if (id) this.sessions.delete(id)
    return {}
  }

  /** For tests: the session store. */
  sessionOf(id: string): SessionState | undefined {
    return this.sessions.get(id)
  }
}

/** Wire the protocol to stdio and the real Capy runtime. */
async function startAcp(): Promise<void> {
  const argv = process.argv.slice(2)
  const config: Config = applyFlags(loadConfig(), parseFlags(argv))
  acpLog('=== startAcp ===', { argv, cwd: process.cwd(), capability: config.capability, model: config.model, hasLogin: Boolean(config.login) })
  const write = (value: unknown): void => {
    if (!value || typeof value !== 'object') return
    acpLog('->', value)
    process.stdout.write(`${JSON.stringify(value)}\n`)
  }

  // Match real devin: even before login the ACP handshake must answer (initialize /
  // session/new) with an empty model list rather than hanging Orca. We connect lazily
  // and surface the real reason through the prompt stream.
  let credentials: Credentials | null = null
  let models: ModelRow[] = []
  let startupError = ''
  try {
    const ensured = await ensureCredentials(config)
    credentials = ensured
    // The ACP side is a CHAT client only: it mints a JWT, reads Capy's model catalog and
    // creates jams + reads SSE. It does NOT open the device tunnel — the Capy Device
    // plugin already holds that one tunnel (same device token allows only ONE
    // connection; a second one gets `4002 displaced`). The jam request carries
    // `deviceId`, so Capy routes the work to the plugin's tunnel.
    const jwt = await mintJwt(credentials.clientJwt, credentials.sessionId)
    models = await fetchModels(jwt, credentials.capyApiKey)
    acpLog('models loaded', { count: models.length, ids: models.map((m) => m.id).slice(0, 20) })
  } catch (error) {
    startupError = error instanceof Error ? error.message : String(error)
    acpLog('startup error', startupError)
    log(`ACP 启动时读取模型目录失败：${startupError}`)
  }

  const runtime: AcpRuntime = {
    models: () => models,
    runPrompt: async (session, text, notifyDelta) => {
      acpLog('runPrompt start', { sessionId: session.id, model: session.model, textPreview: text.slice(0, 80) })
      if (!credentials) {
        notifyDelta(`\n[capy] 尚未配置 Capy 账号：${startupError || '请设置 CAPY_LOGIN 或 ~/.capy-agent/config.json'}`)
        return 'end_turn'
      }
      const chosen = session.model && session.model !== '__unconfigured__'
        ? session.model
        : (config.model || models[0]?.id || '')
      if (!chosen) {
        notifyDelta('\n[capy] 没有可用模型（Capy 模型目录为空）')
        return 'end_turn'
      }
      const jwt = await mintJwt(credentials.clientJwt, credentials.sessionId)
      const dispatcher = dispatcherFor(credentials.proxy)
      const context: TurnContext = {
        jwt,
        orgId: credentials.orgId,
        deviceId: credentials.deviceId,
        capyApiKey: credentials.capyApiKey,
        model: chosen,
        ...(dispatcher ? { dispatcher } : {}),
        // Turn 2+ continues the same jam (POST /jams/{id}/message) instead of creating a
        // new one — keeps context and dodges the jam-creation rate limit.
        ...(session.threadId ? { threadId: session.threadId } : {}),
      }
      acpLog(session.threadId ? 'appendMessage' : 'createJam', { model: chosen, threadId: session.threadId, historyLen: session.history.length })
      let result: Awaited<ReturnType<typeof runTurn>>
      try {
        result = await runTurn(context, session.history, notifyDelta, (threadId) => {
          acpLog('threadId', threadId)
          session.threadId = threadId
        })
      } catch (error) {
        acpLog('runTurn error', {
          message: error instanceof Error ? error.message : String(error),
          stack: error instanceof Error ? error.stack : undefined,
          code: (error as { code?: string })?.code,
        })
        throw error
      }
      acpLog('runPrompt done', { sessionId: session.id, textLen: result.text.length })
      session.history.push({ role: 'assistant', content: result.text })
      return session.cancelled ? 'cancelled' : 'end_turn'
    },
    cancel: (session) => {
      if (!session.threadId || !credentials) return
      const creds = credentials
      void (async () => {
        try {
          const jwt = await mintJwt(creds.clientJwt, creds.sessionId)
          await interruptJam(
            { jwt, orgId: creds.orgId, deviceId: creds.deviceId, capyApiKey: creds.capyApiKey, model: session.model },
            session.threadId as string,
          )
        } catch {}
      })()
    },
  }

  const protocol = new AcpProtocol(runtime, write, config.model, (kind, detail) => {
    acpLog(`trace:${kind}`, detail)
  })

  let buffer = ''
  process.stdin.setEncoding('utf8')
  process.stdin.on('data', (chunk: string) => {
    buffer += chunk
    for (;;) {
      const nl = buffer.indexOf('\n')
      if (nl < 0) break
      const line = buffer.slice(0, nl)
      buffer = buffer.slice(nl + 1)
      protocol.onLine(line)
    }
  })
  const shutdown = (): void => {
    process.exit(0)
  }
  process.stdin.on('end', () => {
    if (buffer.trim()) protocol.onLine(buffer)
    shutdown()
  })
  process.on('SIGINT', shutdown)
  process.on('SIGTERM', shutdown)

  log(`ACP 就绪 · ${models.length} 个模型 · 能力档：${config.capability}`)
}

function parseFlags(argv: string[]): Record<string, string> {
  const flags: Record<string, string> = {}
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i]
    const isFlag = /^--([a-z-]+)$/u.exec(arg)
    if (isFlag && ['login', 'model', 'capability', 'worktree-base', 'device-name'].includes(isFlag[1])) {
      flags[isFlag[1]] = argv[i + 1] ?? ''
      i += 1
    }
  }
  return flags
}

// Only auto-start when run as the entrypoint (importing this module in tests is safe).
const invokedDirectly = path.basename(process.argv[1] ?? '') === 'acp.ts'
if (invokedDirectly) {
  // Capture anything that would otherwise vanish to stderr: crashes, stray rejections.
  process.on('uncaughtException', (error) => {
    acpLog('uncaughtException', { message: error.message, stack: error.stack })
    log(`未捕获异常：${error.message}`)
  })
  process.on('unhandledRejection', (reason) => {
    acpLog('unhandledRejection', reason instanceof Error ? { message: reason.message, stack: reason.stack } : String(reason))
  })
  startAcp().catch((error) => {
    acpLog('startAcp failed', { message: error instanceof Error ? error.message : String(error), stack: error instanceof Error ? error.stack : undefined })
    log(`ACP 启动失败：${error instanceof Error ? error.message : String(error)}`)
    process.exit(1)
  })
}
