// Capy chat runtime: createJam -> getJam (blockers) -> native SSE, ported from the
// channel spec (specs/channels/capy_code_channel.py: _build_prompt, _render_prompt,
// _ask_error, _jam_error, _jam_failure, _stream_thread, _sse_events, stream_chat).
//
// The device tunnel stays connected while a turn runs: the Capy cloud agent uses it
// to run bash / file RPCs on this machine (see device.ts + machine-handlers.ts).
import { appRequest, CapyError, ADS_MODEL_IDS } from './login.ts'
import {
  CAPY_PUBLIC,
  CLIENT_FEATURES_BASE,
  JAM_TIMEOUT_S,
  PROMPT_CHAR_LIMIT,
  REASONING_MODES,
} from './endpoints.ts'

export type ChatRole = 'system' | 'developer' | 'user' | 'assistant' | 'tool'
export interface ChatMessage {
  readonly role: ChatRole
  readonly content: string
}

const CROCKFORD = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'

/** 26-char Crockford base32 ULID, as the jam API expects. */
export function ulid(): string {
  let out = ''
  let now = Date.now()
  for (let shift = 45; shift >= 0; shift -= 5) out += CROCKFORD[(now >> shift) & 31]
  const random = Buffer.from(crypto.getRandomValues(new Uint8Array(10)))
  let big = 0n
  for (const byte of random) big = (big << 8n) | BigInt(byte)
  for (let shift = 75; shift >= 0; shift -= 5) out += CROCKFORD[Number((big >> BigInt(shift)) & 31n)]
  return out
}

function escapePrompt(text: string): string {
  return text.replace(/<<<CAPY:/gu, '<<<CAPY-ESCAPED:')
}

function promptParts(messages: ChatMessage[]): { systems: string[]; turns: [string, string][] } {
  const systems: string[] = []
  const turns: [string, string][] = []
  for (const message of messages) {
    const text = String(message.content ?? '').trim()
    if (!text) continue
    const role = message.role
    if (role === 'system' || role === 'developer') {
      systems.push(text)
      continue
    }
    if (role === 'user') {
      turns.push(['USER', text])
      continue
    }
    if (role === 'assistant') {
      turns.push(['ASSISTANT', text])
      continue
    }
    if (role === 'tool') {
      turns.push(['TOOL', text])
    }
  }
  return { systems, turns }
}

/** messages -> the single Capy `message`, matching upstream's buildPrompt shape. */
export function buildPrompt(messages: ChatMessage[]): string {
  const { systems, turns } = promptParts(messages)
  if (turns.length === 0) {
    throw new CapyError('invalid_request', 'messages 里没有 user/assistant 内容')
  }
  let prompt: string
  if (turns.length === 1 && turns[0][0] === 'USER' && systems.length === 0) {
    prompt = turns[0][1]
  } else {
    const nonce = crypto.randomUUID().replace(/-/gu, '')
    const tag = (label: string) => `<<<CAPY:${nonce}:${label}>>>`
    const blocks: string[] = []
    if (systems.length > 0) blocks.push(`${tag('SYSTEM')}\n${escapePrompt(systems.join('\n'))}`)
    blocks.push(tag('CONVERSATION'))
    for (const [label, text] of turns) blocks.push(`${tag(label)}\n${escapePrompt(text)}`)
    blocks.push(tag('END-CONVERSATION'))
    blocks.push(turns[turns.length - 1][0] === 'ASSISTANT'
      ? 'Continue the last assistant message.'
      : 'Reply to the last user message.')
    prompt = blocks.join('\n\n')
  }
  if (prompt.length > PROMPT_CHAR_LIMIT) {
    throw new CapyError('invalid_request', `提示词超过 ${PROMPT_CHAR_LIMIT} 字符上限`)
  }
  return prompt
}

/** The newest user message text, for appending to an existing jam (Capy holds the history). */
export function latestUserText(messages: ChatMessage[]): string {
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const m = messages[i]
    if (m.role === 'user') {
      const text = String(m.content ?? '').trim()
      if (text) return text
    }
  }
  throw new CapyError('invalid_request', 'messages 里没有新的用户消息')
}

function askError(detail: unknown): CapyError | null {
  if (!detail || typeof detail !== 'object') return null
  const ask = (detail as Record<string, unknown>).ask
  if (!ask || typeof ask !== 'object') return null
  const kind = String((ask as Record<string, unknown>).kind ?? '').trim()
  if (!kind) return null
  if (kind === 'credits') return new CapyError('quota_exhausted', 'Capy 提示额度不足（ask.kind=credits）', 402)
  if (kind === 'desktop') return new CapyError('upstream_unavailable', 'Capy 要求桌面端（ask.kind=desktop）', 503)
  return new CapyError('upstream_unavailable', `Capy 会话被阻塞（ask.kind=${kind}）`, 502)
}

function jamError(payload: Record<string, unknown>): CapyError {
  const code = String(payload.code ?? '').trim()
  const message = String(payload.message ?? '').trim() || 'Capy 线程失败'
  if (code === 'region_unsupported') return new CapyError('invalid_request', message, 403)
  if (code === 'unauthorized') return new CapyError('credential_invalid', message, 401)
  if (code === 'forbidden') return new CapyError('invalid_request', message, 403)
  if (code === 'rate_limited') return new CapyError('quota_exhausted', message, 429)
  if (/quota|credit/iu.test(code)) return new CapyError('quota_exhausted', message)
  if (/ModelSelection/iu.test(code)) return new CapyError('invalid_request', message, 400)
  return new CapyError('upstream_transient', `${message}（${code || 'jam'}）`)
}

function streamError(payload: Record<string, unknown>): CapyError {
  const code = String(payload.code ?? '').trim()
  const message = String(payload.message ?? '').trim() || 'Capy 原生流返回错误'
  if (code === 'region_unsupported') return new CapyError('invalid_request', message, 403)
  if (code === 'unauthorized') return new CapyError('credential_invalid', message, 401)
  if (code === 'forbidden') return new CapyError('invalid_request', message, 403)
  if (code === 'rate_limited') return new CapyError('quota_exhausted', message, 429)
  return new CapyError('upstream_transient', `${message}（${code || 'stream'}）`)
}

export interface StreamFrame {
  readonly delta?: string
  readonly error?: CapyError
  readonly completed?: boolean
}

/** Parse one SSE block into (event name, JSON payload) pairs; tolerates LF and CRLF. */
export function sseEvents(block: string): Array<[string, unknown]> {
  const events: Array<[string, unknown]> = []
  let name = 'message'
  let dataLines: string[] = []
  const flush = () => {
    if (dataLines.length === 0) return
    let payload: unknown = null
    try { payload = JSON.parse(dataLines.join('\n')) } catch { payload = null }
    events.push([name, payload])
    name = 'message'
    dataLines = []
  }
  for (const line of block.split(/\r?\n/u)) {
    if (!line) { flush(); continue }
    if (line.startsWith('event:')) name = line.slice(6).trim() || 'message'
    else if (line.startsWith('data:')) dataLines.push(line.slice(5).replace(/^ /u, ''))
  }
  flush()
  return events
}

/** Native SSE over the public API; yields incremental deltas and a final completed/error frame. */
export async function* streamThread(capyApiKey: string, threadId: string, dispatcher?: unknown): AsyncGenerator<StreamFrame> {
  const url = `${CAPY_PUBLIC}/threads/${encodeURIComponent(threadId)}/stream?until=run`
  const response = await fetch(url, {
    headers: { authorization: `Bearer ${capyApiKey}`, accept: 'text/event-stream' },
    signal: AbortSignal.timeout(10 * 60_000),
    ...(dispatcher ? { dispatcher } : {}),
  } as RequestInit & { dispatcher?: unknown })
  if (!response.ok) {
    const text = await response.text().catch(() => '')
    throw new CapyError('upstream_error', `连接 Capy 流失败（HTTP ${response.status}）${text.slice(0, 200)}`, response.status)
  }
  if (!response.body) throw new CapyError('upstream_error', 'Capy 流没有响应体')

  const partial = new Map<string, string>()
  let lastText = ''
  let lastCall = ''
  let sawDelta = false
  let buffer = ''
  const reader = response.body.getReader()
  const decoder = new TextDecoder()

  const consumeBlock = (block: string): StreamFrame[] => {
    const out: StreamFrame[] = []
    for (const [name, rawPayload] of sseEvents(block)) {
      const payload = rawPayload && typeof rawPayload === 'object' ? rawPayload as Record<string, unknown> : {}
      if (name === 'assistant') {
        const callId = String(payload.callId ?? '').trim()
        const piece = typeof payload.text === 'string' ? payload.text : ''
        if (!callId || !piece) continue
        if (lastCall && callId !== lastCall) lastText = ''
        lastCall = callId
        const previous = partial.get(callId) ?? ''
        if (piece.length < previous.length && previous.startsWith(piece)) {
          partial.set(callId, piece)
          lastText = piece
          continue
        }
        const grows = piece.startsWith(previous)
        const nextText = grows ? piece : previous + piece
        const delta = grows ? piece.slice(previous.length) : piece
        partial.set(callId, nextText)
        lastText = nextText
        if (delta) { sawDelta = true; out.push({ delta }) }
      } else if (name === 'transcript') {
        if (String(payload.source ?? '').trim() !== 'assistant') continue
        const textValue = typeof payload.text === 'string' ? payload.text : ''
        const callId = String(payload.callId ?? '').trim()
        if (!textValue || (callId && lastCall && callId !== lastCall)) continue
        const previous = lastText
        lastText = textValue
        if (!sawDelta) { sawDelta = true; out.push({ delta: textValue }) }
        else if (previous && textValue.startsWith(previous) && textValue.length > previous.length) {
          out.push({ delta: textValue.slice(previous.length) })
        }
      } else if (name === 'error') {
        out.push({ error: streamError(payload) })
        return out
      } else if (name === 'turn') {
        if (String(payload.phase ?? '').trim() === 'end' && String(payload.outcome ?? '').trim() === 'dropped') {
          partial.clear(); lastText = ''; lastCall = ''; sawDelta = false
        }
      } else if (name === 'run') {
        if (String(payload.phase ?? '').trim() === 'end') { out.push({ completed: true }); return out }
      } else if (name === 'done') {
        out.push({ completed: true }); return out
      }
    }
    return out
  }

  let completed = false
  let errored = false
  try {
    for (;;) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      // SSE blocks end at a blank line; support LF and CRLF.
      for (;;) {
        const match = /\r?\n\r?\n/u.exec(buffer)
        if (!match) break
        const block = buffer.slice(0, match.index)
        buffer = buffer.slice(match.index + match[0].length)
        for (const frame of consumeBlock(block)) {
          if (frame.error) { errored = true; yield frame; return }
          if (frame.completed) { completed = true; yield frame; return }
          yield frame
        }
      }
    }
    if (buffer.trim()) {
      for (const frame of consumeBlock(buffer)) {
        if (frame.error) { errored = true; yield frame; return }
        if (frame.completed) { completed = true; yield frame; return }
        yield frame
      }
    }
    if (!completed && !errored) {
      yield { error: new CapyError('upstream_transient', 'Capy 上游流在完成前中断（没有 done / run end）') }
    }
  } finally {
    try { await reader.cancel() } catch {}
  }
}

export interface TurnContext {
  readonly jwt: string
  readonly orgId: string
  readonly deviceId: string
  readonly capyApiKey: string
  readonly model: string
  readonly reasoning?: string
  /** Optional undici dispatcher so this account's HTTP/SSE can go through its proxy. */
  readonly dispatcher?: unknown
  /**
   * Existing jam/thread to continue. When set, the turn appends a message to that jam
   * (POST /jams/{id}/message) instead of creating a new one — this is how Capy keeps
   * one conversation, and it avoids the jam-creation rate limit.
   */
  readonly threadId?: string
}

export interface TurnResult {
  readonly text: string
  readonly threadId: string
}

/** Marks an error we already retried internally, so callers don't retry again. */
export const EXHAUSTED = Symbol.for('capy.retry.exhausted')

/**
 * Retry an idempotent-ish call when Capy throttles it.
 *
 * Capy signals throttling two ways: HTTP 429, and HTTP 400 with an EMPTY body (a real
 * validation error always carries a JSON body). We retry both internally with backoff so
 * the user never sees a 429 (Orca would re-drive the turn on a 429) and a transient 400
 * self-recovers. Everything is swallowed into a readable message after the last attempt.
 */
export async function withRateLimitRetry(
  call: () => Promise<unknown>,
  attempts = 9,
  baseDelayMs = 2000,
  maxDelayMs = 30_000,
): Promise<Record<string, unknown>> {
  let lastError: unknown
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    try {
      return (await call()) as Record<string, unknown>
    } catch (error) {
      lastError = error
      const status = (error as { statusCode?: number })?.statusCode
      const message = error instanceof Error ? error.message : String(error)
      // 429 = throttled. 400 with no body suffix (nothing after "HTTP 400") = throttled.
      const throttled = status === 429 || (status === 400 && /HTTP 400\s*$/u.test(message))
      if (!throttled || attempt === attempts - 1) break
      const delay = Math.min(baseDelayMs * 2 ** attempt, maxDelayMs)
      await new Promise((resolve) => setTimeout(resolve, delay))
    }
  }
  // Exhausted: surface a plain, non-429 error so callers (and Orca) never auto-retry.
  const message = lastError instanceof Error ? lastError.message : String(lastError)
  const readable = /HTTP 400\s*$/u.test(message)
    ? 'Capy 建会话被限流了（已自动重试约 2 分钟）。请稍等片刻再发，或换一个新会话。'
    : message
  const err = new CapyError('upstream_transient', readable)
  ;(err as { code?: string; statusCode?: number } & Record<symbol, unknown>)[EXHAUSTED] = true
  throw err
}

/** One chat turn: createJam -> getJam -> stream. Throws CapyError with the real reason. */
export async function runTurn(
  context: TurnContext,
  messages: ChatMessage[],
  onDelta: (text: string) => void,
  onThread?: (threadId: string) => void,
): Promise<TurnResult> {
  // Continuing an existing jam: Capy already holds the conversation there, so we send
  // just the newest user line. Only a brand-new jam gets the folded multi-turn prompt.
  const prompt = context.threadId
    ? latestUserText(messages)
    : buildPrompt(messages)
  const target = context.model
  const reasoning = context.reasoning && REASONING_MODES.includes(context.reasoning as never)
    ? context.reasoning
    : ''
  const jamId = `jam_${ulid()}`
  const body = {
    jamId,
    requestId: ulid(),
    title: null,
    message: prompt,
    model: { modelId: target, reasoningMode: reasoning || null, modes: null },
    mentions: null,
    files: null,
    clientKey: crypto.randomUUID(),
    machineSize: null,
    device: { deviceId: context.deviceId, workspace: { kind: 'worktree' } },
    branches: null,
    environmentVariables: null,
    slackChannelId: null,
    promptVariant: null,
    personal: null,
    memberIds: null,
  }
  const extraHeaders = ADS_MODEL_IDS.has(target)
    ? { 'x-capy-client-features': `${CLIENT_FEATURES_BASE},ads-models` }
    : undefined
  const extra = {
    ...(extraHeaders ? { headers: extraHeaders } : {}),
    timeoutMs: JAM_TIMEOUT_S * 1000,
    ...(context.dispatcher ? { dispatcher: context.dispatcher } : {}),
  }

  // Continue an existing conversation (POST /jams/{id}/message) or start a new jam.
  // Capy keeps one conversation per jam; appending keeps context and avoids the
  // jam-creation rate limit (HTTP 400 with an empty body when creating too fast).
  const createNewJam = async (): Promise<string> => {
    const created = await withRateLimitRetry(() => appRequest(
      context.jwt,
      'POST',
      `/orgs/${encodeURIComponent(context.orgId)}/jams`,
      body,
      extra,
    )) as Record<string, unknown>
    const newId = String(created.id ?? '').trim()
    if (!newId) throw new CapyError('upstream_error', 'Capy 创建会话没有返回 id')
    const machine = (created.primaryMachine ?? {}) as Record<string, unknown>
    if (String(machine.kind ?? '').trim() !== 'device') {
      throw new CapyError('upstream_error', `Capy 没有把会话放到设备（primaryMachine=${String(machine.kind ?? '空')}）`)
    }
    return newId
  }

  let threadId: string
  if (context.threadId) {
    const id = context.threadId
    const messageBody = {
      text: prompt,
      files: null,
      delivery: 'interrupt',
      clientKey: body.clientKey,
      model: { modelId: target, reasoningMode: reasoning || null },
      clientFeatures: ADS_MODEL_IDS.has(target)
        ? [...CLIENT_FEATURES_BASE.split(','), 'ads-models']
        : CLIENT_FEATURES_BASE.split(','),
    }
    try {
      await withRateLimitRetry(() => appRequest(
        context.jwt,
        'POST',
        `/orgs/${encodeURIComponent(context.orgId)}/jams/${encodeURIComponent(id)}/message`,
        messageBody,
        extra,
      ))
      threadId = id
    } catch (error) {
      // The bound jam is gone (deleted/archived) or not appendable: start a fresh jam so
      // the turn still works instead of failing the whole conversation.
      const status = (error as { statusCode?: number })?.statusCode
      if (status !== 404 && status !== 410 && status !== 403) throw error
      threadId = await createNewJam()
      onThread?.(threadId)
    }
  } else {
    threadId = await createNewJam()
    onThread?.(threadId)
  }

  const detail = (await appRequest(
    context.jwt,
    'GET',
    `/orgs/${encodeURIComponent(context.orgId)}/jams/${encodeURIComponent(threadId)}`,
    undefined,
    context.dispatcher ? { dispatcher: context.dispatcher } : {},
  )) as Record<string, unknown>
  const blocked = askError(detail)
  if (blocked) throw blocked

  let text = ''
  let completed = false
  try {
    for await (const frame of streamThread(context.capyApiKey, threadId, context.dispatcher)) {
      if (frame.error) throw frame.error
      if (frame.completed) {
        completed = true
        if (!text) {
          const failure = await jamFailure(context, threadId)
          if (failure) throw failure
        }
        break
      }
      if (frame.delta) {
        text += frame.delta
        onDelta(frame.delta)
      }
    }
  } finally {
    if (!completed) await interruptJam(context, threadId).catch(() => {})
  }
  return { text, threadId }
}

async function jamFailure(context: TurnContext, threadId: string): Promise<CapyError | null> {
  const route = `/orgs/${encodeURIComponent(context.orgId)}/jams/${encodeURIComponent(threadId)}`
  let detail: Record<string, unknown>
  try {
    detail = (await appRequest(context.jwt, 'GET', route, undefined, context.dispatcher ? { dispatcher: context.dispatcher } : {})) as Record<string, unknown>
  } catch {
    return new CapyError('upstream_transient', 'Capy 会话完成但没有返回正文（查询会话状态失败）')
  }
  const blocked = askError(detail)
  if (blocked) return blocked
  if (String(detail.status ?? '') !== 'failed') {
    return new CapyError('upstream_transient', 'Capy 会话已结束但没有返回任何正文（session-config 与 SSE 均正常）')
  }
  try {
    const events = (await appRequest(context.jwt, 'GET', `${route}/events?limit=50`, undefined, context.dispatcher ? { dispatcher: context.dispatcher } : {})) as Record<string, unknown>
    const items = Array.isArray(events) ? events : Array.isArray(events.items) ? events.items : []
    for (const item of [...items].reverse()) {
      if (!item || typeof item !== 'object') continue
      const record = item as Record<string, unknown>
      if (String(record.kind ?? '') !== 'error') continue
      const payload = record.payload && typeof record.payload === 'object'
        ? record.payload as Record<string, unknown>
        : {}
      return jamError(payload)
    }
  } catch {
    // Fall through to the generic failure.
  }
  return new CapyError('upstream_transient', 'Capy 会话失败，但没有返回错误详情')
}

export async function interruptJam(context: TurnContext, threadId: string): Promise<void> {
  await appRequest(
    context.jwt,
    'POST',
    `/orgs/${encodeURIComponent(context.orgId)}/jams/${encodeURIComponent(threadId)}/interrupt`,
    {},
  )
}