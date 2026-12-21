// Capy login + device pairing, ported from the channel spec
// (specs/channels/capy_code_channel.py: _parse_login_blob, _credential_of,
// _resolve_session_id, _mint_jwt, _derive_login, _pair_device).
//
// Two paths:
// - "pair": paste the browser login blob (Copy all as cURL / cookie header /
//   HAR / cookies.txt / Cookie-Editor JSON) and the client derives the Clerk
//   JWT, picks the org, runs the device-code flow and stores the capyd_ token.
// - "import": paste deviceId + orgId + capyd_ token directly (from the Capy
//   device page or from the channel spec's account fields).
import os from 'node:os'
import {
  ADS_MODEL_IDS,
  CAPY_APP,
  CAPY_APP_ORIGIN,
  CAPY_DOWNLOAD_URL,
  CAPY_FAPI,
  CAPY_ORIGIN,
  CAPY_PUBLIC,
  CLIENT_FEATURES_BASE,
  DESKTOP_CHROME_VERSION,
  DESKTOP_ELECTRON_VERSION,
  FALLBACK_DESKTOP_VERSION,
  EXTRA_FREE_MODELS,
  FREE_MODEL_IDS,
  REASONING_MODES,
} from './endpoints.ts'

export class CapyError extends Error {
  readonly code: string
  readonly statusCode?: number
  constructor(code: string, message: string, statusCode?: number) {
    super(message)
    this.code = code
    this.statusCode = statusCode
  }
}

const TAG_NAME_RE = /^[A-Za-z0-9!#$%&'*+.^_`|~-]+$/

function clean(value: unknown): string {
  return typeof value === 'string' ? value.trim() : ''
}

function jwtPayload(token: string): Record<string, unknown> | null {
  const parts = token.split('.')
  if (parts.length !== 3) return null
  try {
    const json = Buffer.from(parts[1], 'base64url').toString('utf8')
    const parsed: unknown = JSON.parse(json)
    if (parsed && typeof parsed === 'object') return parsed as Record<string, unknown>
  } catch {
    return null
  }
  return null
}

/** Cookie string / Cookie-Editor JSON -> [(name, value)]. */
export function pairsOf(text: string): Array<[string, string]> {
  const pairs: Array<[string, string]> = []
  const addPairs = (raw: string) => {
    for (const item of pairsOfJson(raw)) pairs.push(item)
    for (const line of raw.split(/\r?\n/)) {
      // One cookie header line holds several `;`-separated name=value pairs.
      for (const part of line.split(';')) {
        const at = part.indexOf('=')
        if (at <= 0) continue
        const name = part.slice(0, at).trim()
        const value = part.slice(at + 1).trim()
        if (TAG_NAME_RE.test(name) && value) pairs.push([name, value])
      }
    }
  }
  const asJson = pairsOfJson(text)
  if (asJson.length) return asJson
  addPairs(text)
  return pairs.filter(([name]) => TAG_NAME_RE.test(name))
}

function pairsOfJson(text: string): Array<[string, string]> {
  const pairs: Array<[string, string]> = []
  try {
    const parsed: unknown = JSON.parse(text)
    const visit = (node: unknown) => {
      if (Array.isArray(node)) {
        for (const item of node) {
          if (item && typeof item === 'object') {
            const record = item as Record<string, unknown>
            if (typeof record.name === 'string' && typeof record.value === 'string') {
              pairs.push([record.name, record.value])
            } else if (typeof record.cookie === 'string') {
              visit(record.cookie)
            }
          }
        }
        return
      }
      if (node && typeof node === 'object') {
        const record = node as Record<string, unknown>
        for (const [key, value] of Object.entries(record)) {
          if (typeof value === 'string' && key === 'cookie') visit(value)
          else if (typeof value === 'string' && /^[A-Za-z0-9_.-]+$/u.test(key)) pairs.push([key, value])
        }
      }
    }
    visit(parsed)
  } catch {
    return []
  }
  return pairs
}

function curlCookieHeaderOf(line: string): string {
  const header = /-H\s+['"]?([^'"]+)['"]?/.exec(line)?.[1] ?? ''
  const cookie = /^cookie\s*:\s*(.+)$/iu.exec(header.trim())?.[1] ?? ''
  return cookie.trim()
}

function isCurlBlock(text: string): boolean {
  return /^\s*curl\s+['"]/.test(text) || text.includes('-H ') || text.includes('-b ')
}

function cookiesFromHar(text: string): Array<[string, string]> {
  const pairs: Array<[string, string]> = []
  try {
    const entries = JSON.parse(text)
    if (!Array.isArray(entries)) return []
    for (const entry of entries) {
      const request = (entry as Record<string, unknown>)?.request
      if (!request || typeof request !== 'object') continue
      const headers = (request as Record<string, unknown>).headers
      if (!Array.isArray(headers)) continue
      for (const header of headers) {
        const name = (header as Record<string, unknown>)?.name
        if (String(name ?? '').toLowerCase() !== 'cookie') continue
        const value = (header as Record<string, unknown>)?.value
        if (typeof value !== 'string') continue
        for (const pair of pairsOf(value)) pairs.push(pair)
      }
    }
  } catch {
    return []
  }
  return pairs
}

function cookiesFromTxt(text: string): Array<[string, string]> {
  const pairs: Array<[string, string]> = []
  const lines = text.split(/\r?\n/)
  let domain = ''
  let path = '/'
  for (const line of lines) {
    const trimmed = line.trim()
    if (!trimmed) continue
    // cookies.txt: `#HttpOnly_<domain>\tTRUE\t/\tFALSE\t0\tname\tvalue` is a real
    // cookie row, not a comment; the leading `#HttpOnly_` marks the HttpOnly flag.
    const body = trimmed.startsWith('#HttpOnly_') ? trimmed.slice('#HttpOnly_'.length) : trimmed
    if (body.startsWith('#')) continue
    const fields = body.split(/\t+/)
    if (fields.length >= 7) {
      domain = fields[0]
      path = fields[2]
      pairs.push([fields[5], fields[6]])
      continue
    }
    if (!trimmed.startsWith('#HttpOnly_')) {
      const at = body.indexOf('=')
      if (at > 0) pairs.push([body.slice(0, at).trim(), body.slice(at + 1).trim()])
    }
  }
  return pairs.filter(([name]) => TAG_NAME_RE.test(name))
}

/** One-box login: the whole blob is parsed here (cURL / HAR / cookies.txt / cookie string / JSON). */
export function parseLoginBlob(text: string): string {
  const pairs: Array<[string, string]> = []
  const seen = new Set<string>()
  const add = (list: Array<[string, string]> | undefined) => {
    for (const [name, value] of list ?? []) {
      if (seen.has(name)) continue
      seen.add(name)
      pairs.push([name, value])
    }
  }
  if (isCurlBlock(text)) {
    for (const line of text.split(/\r?\n/)) {
      const header = curlCookieHeaderOf(line)
      if (header) add(pairsOf(header))
      const bare = /-b\s+['"]?([^'"]+)['"]?/.exec(line)?.[1]
      if (bare) add(pairsOf(bare.trim()))
    }
  }
  const harPairs = cookiesFromHar(text)
  if (harPairs.length) add(harPairs)
  if (/^#(?: Netscape| HttpOnly)/m.test(text) || text.includes('\t')) add(cookiesFromTxt(text))
  add(pairsOf(text))
  return pairs.map(([name, value]) => `${name}=${value}`).join('; ')
}

/** Cookie text -> (client JWT, session id). Missing __client is a hard error. */
export function credentialOf(cookieText: string): { clientJwt: string; sessionId: string } {
  const cookies = new Map<string, string>()
  for (const [name, value] of pairsOf(cookieText)) {
    if (!cookies.has(name)) cookies.set(name, value)
  }
  const clientJwt = clean(cookies.get('__client'))
  if (!clientJwt) {
    if (['clerk_active_context', '__session', '__client_uat'].some((name) => cookies.has(name))) {
      throw new CapyError('credential_invalid',
        '这段是 capy.ai 域的 Cookie，缺 clerk.capy.ai 域的 __client（换票必须用它）。最快：F12 -> Network -> 筛 clerk.capy.ai -> 右键任意请求 -> Copy -> Copy all as cURL，整段粘贴会同时带上两个域。')
    }
    throw new CapyError('credential_invalid',
      'Cookie 缺少 __client：请粘贴发往 clerk.capy.ai 请求的完整 cookie 头（F12 -> Network -> clerk.capy.ai 请求 -> Request Headers -> cookie）')
  }
  if (jwtPayload(clientJwt) === null) {
    throw new CapyError('credential_invalid', 'Cookie 的 __client 不是有效 JWT，请重新复制')
  }
  let sessionId = ''
  const active = clean(cookies.get('clerk_active_context'))
  if (active) sessionId = active.split(':', 1)[0].trim()
  let opaque = ''
  const candidates = [cookies.get('__session')]
  for (const [key, value] of cookies) {
    if (/^__session_[A-Za-z0-9_]+$/u.test(key)) candidates.push(value)
  }
  for (const candidate of candidates) {
    if (sessionId || !candidate) continue
    const parts = String(candidate).split('.')
    if (parts.length !== 3) {
      opaque = opaque || String(candidate)
      continue
    }
    const payload = jwtPayload(candidate)
    if (payload && typeof payload.sid === 'string') sessionId = payload.sid.trim()
  }
  if (!sessionId) sessionId = clean(cookies.get('sessionId'))
  if (!sessionId && opaque) sessionId = opaque
  return { clientJwt, sessionId }
}

let desktopVersion: string | null = null
let desktopVersionAt = 0
let desktopProbed = false

/** Desktop UA: Capy/x.y.z from the download page; Chrome/Electron segments are verified constants. */
export async function desktopUserAgent(): Promise<string> {
  const now = Date.now()
  // Cache BOTH outcomes (success 24h, failure 5min) — the probe hits a web page with a
  // 1.5s timeout, and appRequest calls this on every request (mintJwt, /me, /models …).
  // Without a negative cache, a failed probe re-ran on every call (slow model listing).
  const ttl = desktopVersion ? 24 * 60 * 60 * 1000 : 5 * 60 * 1000
  if (desktopProbed && now - desktopVersionAt < ttl) {
    return desktopUserAgentWith(desktopVersion ?? FALLBACK_DESKTOP_VERSION)
  }
  try {
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), 1_500)
    timer.unref?.()
    const response = await fetch(CAPY_DOWNLOAD_URL, { signal: controller.signal })
    clearTimeout(timer)
    if (response.ok) {
      const html = await response.text()
      const match = /Version\s+(\d+\.\d+\.\d+)/.exec(html)
      if (match) desktopVersion = match[1]
    }
  } catch {
    // Negative cache handled below.
  }
  desktopVersionAt = now
  desktopProbed = true
  return desktopUserAgentWith(desktopVersion ?? FALLBACK_DESKTOP_VERSION)
}

function desktopUserAgentWith(version: string): string {
  return `Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Capy/${version} Chrome/${DESKTOP_CHROME_VERSION} Electron/${DESKTOP_ELECTRON_VERSION} Safari/537.36`
}

function desktopSecChUa(): string {
  const major = DESKTOP_CHROME_VERSION.split('.')[0] ?? ''
  return `"Not:A-Brand";v="8", "Chromium";v="${major}"`
}

async function appHeaders(jwt: string): Promise<Record<string, string>> {
  return {
    authorization: `Bearer ${jwt}`,
    accept: '*/*',
    'accept-language': 'en-US',
    'content-type': 'application/json',
    origin: CAPY_APP_ORIGIN,
    priority: 'u=1, i',
    'sec-ch-ua': desktopSecChUa(),
    'sec-ch-ua-mobile': '?0',
    'sec-ch-ua-platform': '"Windows"',
    'sec-fetch-dest': 'empty',
    'sec-fetch-mode': 'cors',
    'sec-fetch-site': 'cross-site',
    'user-agent': await desktopUserAgent(),
    'x-capy-client-surface': 'desktop',
    'x-capy-client-features': CLIENT_FEATURES_BASE,
    'x-capy-client-timezone': 'UTC',
  }
}

async function appRequest(
  jwt: string,
  method: string,
  route: string,
  body?: unknown,
  options: { headers?: Record<string, string>; timeoutMs?: number; dispatcher?: unknown } = {},
): Promise<unknown> {
  const timeoutMs = options.timeoutMs ?? 30_000
  const headers = { ...(await appHeaders(jwt)), ...(options.headers ?? {}) }
  const init: RequestInit & { dispatcher?: unknown } = {
    method,
    headers,
    signal: AbortSignal.timeout(timeoutMs),
    ...(options.dispatcher ? { dispatcher: options.dispatcher } : {}),
  }
  if (body !== undefined) init.body = JSON.stringify(body)
  let response: Response
  try {
    response = await fetch(`${CAPY_APP}${route}`, init)
  } catch (error) {
    throw new CapyError('upstream_unreachable', `Capy 不可达：${error instanceof Error ? error.message : String(error)}`)
  }
  const text = await response.text()
  let payload: unknown = null
  try { payload = JSON.parse(text) } catch {}
  if (!response.ok) {
    const retryAfter = response.headers.get('retry-after')
    const detail = clean(text).slice(0, 300)
    // A 400/429 with an empty body and a `retry-after` header is Capy rate limiting
    // (e.g. too many jams created in a short window). Make that legible.
    const hint = response.status === 429
      ? '（Capy 限流，请稍后重试）'
      : (response.status === 400 && !detail && retryAfter !== null)
        ? '（可能是请求过频被限流，请稍后重试）'
        : ''
    const suffix = detail ? `：${detail}` : hint
    throw new CapyError('upstream_error', `Capy 返回 HTTP ${response.status}${suffix}`, response.status)
  }
  return payload
}

/** Query Clerk for the active session when the cookie carries no usable session id. */
export async function resolveSessionId(clientJwt: string, sessionId: string): Promise<string> {
  if (clean(sessionId)) return clean(sessionId)
  let response: Response
  try {
    response = await fetch(`${CAPY_FAPI}/v1/client?_clerk_js_version=5.54.0`, {
      headers: { accept: 'application/json', origin: CAPY_ORIGIN, cookie: `__client=${clientJwt}` },
      signal: AbortSignal.timeout(20_000),
    })
  } catch (error) {
    throw new CapyError('upstream_unreachable', `查询 Capy 登录会话失败：${error instanceof Error ? error.message : String(error)}`)
  }
  if (response.status === 401 || response.status === 404) {
    throw new CapyError('credential_invalid', 'Capy 登录已失效：Clerk 不认识这个 __client，请重新复制 Cookie', 401)
  }
  if (!response.ok) {
    throw new CapyError('upstream_error', `查询 Capy 登录会话失败（HTTP ${response.status}）`, response.status)
  }
  const payload = (await response.json()) as Record<string, unknown>
  const data = payload.response && typeof payload.response === 'object'
    ? payload.response as Record<string, unknown>
    : payload
  const lastActive = clean(data.last_active_session_id)
  const sessions = Array.isArray(data.sessions) ? data.sessions : []
  const active = sessions.filter((item) => item && typeof item === 'object' && String((item as Record<string, unknown>).status ?? '') === 'active')
  let picked = ''
  if (lastActive) picked = lastActive
  else if (active.length === 1) picked = clean((active[0] as Record<string, unknown>).id)
  else if (active.length) picked = clean((active[0] as Record<string, unknown>).id)
  if (!picked) {
    throw new CapyError('credential_invalid', 'Capy 登录会话已失效：Clerk 上没有活跃会话，请重新登录后复制 Cookie', 401)
  }
  return picked
}

/** Clerk token exchange; the JWT's azp must be https://capy.ai. */
export async function mintJwt(clientJwt: string, sessionId: string): Promise<string> {
  if (!clientJwt) {
    throw new CapyError('credential_invalid', 'Capy 登录凭据不完整（缺 __client），请重新粘贴 Cookie 登录串')
  }
  const sid = await resolveSessionId(clientJwt, sessionId)
  let response: Response
  try {
    response = await fetch(`${CAPY_FAPI}/v1/client/sessions/${encodeURIComponent(sid)}/tokens`, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        origin: CAPY_ORIGIN,
        cookie: `__client=${clientJwt}`,
      },
      body: '{}',
      signal: AbortSignal.timeout(20_000),
    })
  } catch (error) {
    throw new CapyError('upstream_unreachable', `Capy Clerk 换票失败：${error instanceof Error ? error.message : String(error)}`)
  }
  if (response.status === 429) {
    throw new CapyError('quota_exhausted', 'Capy Clerk 换票被限流（HTTP 429），请稍后重试', 429)
  }
  if (response.status !== 200) {
    throw new CapyError('credential_invalid', `Capy 会话换票失败（HTTP ${response.status}），请重新登录`, 401)
  }
  const payload = (await response.json()) as Record<string, unknown>
  const jwt = clean(payload.jwt) || clean(
    (payload.response && typeof payload.response === 'object' ? (payload.response as Record<string, unknown>).jwt : ''),
  )
  if (!jwt) throw new CapyError('upstream_error', 'Capy 会话换票没有返回 JWT')
  const azp = (jwtPayload(jwt) ?? {}).azp
  if (azp !== CAPY_ORIGIN) {
    throw new CapyError('credential_invalid', `Capy 换票拿到的 JWT 没有 azp=https://capy.ai（实际 ${String(azp)}），请重新登录`, 401)
  }
  return jwt
}

function pickOrg(orgs: unknown[], preferred: string): string {
  const ids = orgs.filter((item) => item && typeof item === 'object').map((item) => clean((item as Record<string, unknown>).id)).filter(Boolean)
  if (preferred && ids.includes(preferred)) return preferred
  return ids.length === 1 ? ids[0] : ''
}

function deviceOs(): string {
  if (process.platform === 'win32') return 'win32'
  if (process.platform === 'darwin') return 'darwin'
  return 'linux'
}

function deviceArch(): string {
  return process.arch === 'arm64' ? 'arm64' : 'x86_64'
}

export interface PairResult {
  readonly orgId: string
  readonly deviceId: string
  readonly name: string
  readonly token: string
  readonly jwt: string
  /** Login derivation the CLI/ACP side needs to mint JWTs and read Capy's model catalog. */
  readonly clientJwt: string
  readonly sessionId: string
  readonly capyApiKey: string
  readonly accountId: string
}

/** Full pairing flow: cookie blob -> Clerk JWT -> org -> device code -> capyd_ token. */
export async function pairDevice(loginBlob: string, deviceName: string): Promise<PairResult> {
  const cookieText = parseLoginBlob(loginBlob)
  const { clientJwt, sessionId } = credentialOf(cookieText)
  const jwt = await mintJwt(clientJwt, sessionId)
  const me = (await appRequest(jwt, 'GET', '/me')) as Record<string, unknown>
  const orgsRaw = await appRequest(jwt, 'GET', '/organizations')
  let orgs = orgsRaw
  if (orgsRaw && typeof orgsRaw === 'object' && Array.isArray((orgsRaw as Record<string, unknown>).items)) {
    orgs = (orgsRaw as Record<string, unknown>).items
  }
  if (!Array.isArray(orgs)) orgs = []
  const preferred = me.preferences && typeof me.preferences === 'object'
    ? clean((me.preferences as Record<string, unknown>).preferredOrgId)
    : ''
  const orgId = pickOrg(orgs as unknown[], preferred)
  if (!orgId) {
    if ((orgs as unknown[]).length > 1) {
      throw new CapyError('invalid_request', '这个 Capy 账号有多个组织，暂不支持在登录时选择组织，请先在 Capy 里设置默认组织')
    }
    throw new CapyError('invalid_request', '这个 Capy 账号没有组织（org），请先在 Capy 里完成初始化')
  }
  const name = deviceName || defaultDeviceName()
  const start = (await appRequest(jwt, 'POST', '/devices/code', {
    hostname: name,
    os: deviceOs(),
    arch: deviceArch(),
  })) as Record<string, unknown>
  const userCode = clean(start.userCode)
  const deviceCode = clean(start.deviceCode)
  const interval = Math.max(Number(start.pollIntervalSeconds) || 5, 1)
  if (!userCode || !deviceCode) {
    throw new CapyError('upstream_error', 'Capy 设备码接口没有返回 userCode/deviceCode')
  }
  await appRequest(jwt, 'POST', `/orgs/${encodeURIComponent(orgId)}/devices/code/approve`, { userCode, name })
  for (let i = 0; i < 10; i += 1) {
    let poll: Record<string, unknown>
    try {
      poll = (await appRequest(jwt, 'POST', '/devices/code/poll', { deviceCode })) as Record<string, unknown>
    } catch (error) {
      if ((error as CapyError)?.statusCode === 401) throw error
      await sleep(interval * 1000)
      continue
    }
    const status = clean(poll.status)
    if (status === 'approved') {
      const enrolled = (poll.enrolled ?? {}) as Record<string, unknown>
      const device = (enrolled.device ?? {}) as Record<string, unknown>
      const token = clean(enrolled.token)
      const deviceId = clean(device.id)
      const enrolledOrg = clean(enrolled.orgId) || orgId
      if (enrolledOrg !== orgId) {
        throw new CapyError('invalid_request', `Capy 设备配对到了另一个组织（${enrolledOrg}），请重新登录`)
      }
      if (!token.startsWith('capyd_') || !deviceId) {
        throw new CapyError('upstream_error', 'Capy 设备码已批准，但没有返回 deviceId/token')
      }
      // Also derive the CLI-side login fields (capy_ API key) so the ACP/CLI process
      // can read Capy's model catalog without a separate login step.
      const { clientJwt: cj, sessionId: sid, capyApiKey, accountId } = await deriveLogin(loginBlob)
      return { orgId: enrolledOrg, deviceId, name, token, jwt, clientJwt: cj, sessionId: sid, capyApiKey, accountId }
    }
    if (status === 'denied' || status === 'expired') {
      throw new CapyError('invalid_request', `Capy 设备码配对${status === 'denied' ? '被拒绝' : '已过期'}，请重试`)
    }
    await sleep(interval * 1000)
  }
  throw new CapyError('upstream_timeout', '等待 Capy 设备码批准超时（约 1 分钟）')
}

/** Rename the paired device so the name matches what we use at hello time. */
export async function renameDevice(jwt: string, orgId: string, deviceId: string, name: string): Promise<void> {
  await appRequest(jwt, 'PATCH', `/orgs/${encodeURIComponent(orgId)}/devices/${encodeURIComponent(deviceId)}`, { name })
}

/** Poll the device list until Capy marks this device connected (server-side gate for jams). */
export async function waitConnected(jwt: string, orgId: string, deviceId: string, timeoutMs = 20_000): Promise<boolean> {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    const devices = (await appRequest(jwt, 'GET', `/orgs/${encodeURIComponent(orgId)}/devices`).catch(() => [])) as unknown[]
    for (const item of Array.isArray(devices) ? devices : []) {
      if (item && typeof item === 'object' && clean((item as Record<string, unknown>).id) === deviceId && (item as Record<string, unknown>).connected === true) {
        return true
      }
    }
    await sleep(400)
  }
  return false
}

/** Device name: hostname preferred, cleaned; CAPY_DEVICE_NAME override. */
export function defaultDeviceName(): string {
  const override = clean(process.env.CAPY_DEVICE_NAME || process.env.MAGPIE_CAPY_DEVICE_NAME)
  if (override) return override.slice(0, 80)
  let host = ''
  try { host = os.hostname() } catch {}
  let user = ''
  try { user = os.userInfo().username } catch {}
  if (!user) user = clean(process.env.USERNAME || process.env.USER)
  const raw = host || user || 'capy-headless'
  return raw.replace(/[^A-Za-z0-9._@-]+/gu, '-').replace(/^-+|-+$/gu, '').slice(0, 80) || 'capy-headless'
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

export interface LoginDerivation {
  readonly clientJwt: string
  readonly sessionId: string
  readonly orgId: string
  readonly capyApiKey: string
  readonly accountId: string
  readonly jwt: string
}

/**
 * Cookie login derivation, ported from the spec's `_derive_login`: Clerk JWT ->
 * account -> org -> mint the `capy_` API key the public SSE reads with.
 */
export async function deriveLogin(loginBlob: string): Promise<LoginDerivation> {
  const cookieText = parseLoginBlob(loginBlob)
  const { clientJwt, sessionId: cookieSession } = credentialOf(cookieText)
  const sessionId = await resolveSessionId(clientJwt, cookieSession)
  const jwt = await mintJwt(clientJwt, sessionId)

  const me = (await appRequest(jwt, 'GET', '/me')) as Record<string, unknown>
  const orgsRaw = await appRequest(jwt, 'GET', '/organizations')
  let orgs: unknown = orgsRaw
  if (orgsRaw && typeof orgsRaw === 'object' && Array.isArray((orgsRaw as Record<string, unknown>).items)) {
    orgs = (orgsRaw as Record<string, unknown>).items
  }
  if (!Array.isArray(orgs)) orgs = []
  const preferred = me.preferences && typeof me.preferences === 'object'
    ? clean((me.preferences as Record<string, unknown>).preferredOrgId)
    : ''
  const orgId = pickOrg(orgs as unknown[], preferred)
  if (!orgId) {
    if ((orgs as unknown[]).length > 1) {
      throw new CapyError('invalid_request', '这个 Capy 账号有多个组织，暂不支持自动选择，请先在 Capy 里设置默认组织')
    }
    throw new CapyError('invalid_request', '这个 Capy 账号没有组织（org），请先在 Capy 里完成初始化')
  }

  const keyBody = (await appRequest(jwt, 'POST', `/orgs/${encodeURIComponent(orgId)}/api-keys`, {
    name: 'orca-capy-agent',
  })) as Record<string, unknown>
  const capyApiKey = clean(keyBody.plaintext)
  if (!capyApiKey.startsWith('capy_')) {
    throw new CapyError('upstream_error', 'Capy 没有返回 API Key 明文（plaintext）')
  }
  const accountId = clean(me.email) || clean(me.id)
  return { clientJwt, sessionId, orgId, capyApiKey, accountId, jwt }
}

export interface ModelRow {
  readonly id: string
  readonly name: string
  readonly ownedBy: string
  /** True when the model costs nothing (pricing input AND output are 0). */
  readonly free: boolean
  /** Reason the model must be hidden (unavailable / requires own key), or ''. */
  readonly unusable: string
}

/** Price multiplier (same formula as the channel spec): 0 when both prices are 0. */
const PRICE_BASE_IN = 2.5
const PRICE_BASE_OUT = 15

function priceMultiplier(raw: Record<string, unknown>): number | null {
  const pricing = raw.pricing && typeof raw.pricing === 'object'
    ? raw.pricing as Record<string, unknown>
    : null
  if (!pricing) return null
  const input = Number(pricing.input)
  const output = Number(pricing.output)
  if (!Number.isFinite(input) || !Number.isFinite(output)) return null
  if (input === 0 && output === 0) return 0
  return Math.round(((input / PRICE_BASE_IN + output / PRICE_BASE_OUT) / 2) * 100) / 100
}

/**
 * A model is free when EITHER:
 *   - Capy flags it as an ads-supported free model (`ads === true`), or
 *   - its price multiplier is 0 (pricing input AND output are 0).
 */
function isFreeModel(raw: Record<string, unknown>): boolean {
  if (raw.ads === true) return true
  return priceMultiplier(raw) === 0
}

/** Why a catalog row can't be used for a jam (empty string = usable). */
function unusableReason(raw: Record<string, unknown>): string {
  if (raw.unavailable === true) return 'unavailable'
  if (raw.byok === true) return 'byok'
  const auth = clean(raw.auth)
  if (auth && auth !== 'capy') return `auth:${auth}`
  return ''
}

function modelRow(raw: Record<string, unknown>): ModelRow {
  const id = clean(raw.id)
  return {
    id,
    name: clean(raw.name) || id,
    ownedBy: id.includes('/') ? id.split('/')[0] : 'capy',
    free: isFreeModel(raw),
    unusable: unusableReason(raw),
  }
}

/**
 * Model catalog limited to free models, two sources merged:
 *   - rows Capy marks as free: `ads === true`, or price multiplier == 0 (pricing 0/0);
 *   - the known ads-supported free models (`-ads`), which the App catalog may not list.
 * Unavailable / own-key rows are dropped. Free models first, stable by id, so the picker
 * shows exactly the free choices (ads + multiplier-0) and never a paid model.
 *
 * App-side `/models` (carries pricing) is preferred; the public `/api/v1/models` is the
 * fallback. Returns [] when nothing free is available (never a fake/static list).
 */
export async function fetchModels(jwt: string, capyApiKey: string): Promise<ModelRow[]> {
  let items: unknown = []
  if (jwt) {
    try {
      const payload = await appRequest(jwt, 'GET', '/models')
      if (Array.isArray(payload)) items = payload
    } catch {
      // Fall through to the public catalog.
    }
  }
  if (!Array.isArray(items) || items.length === 0) {
    const response = await fetch(`${CAPY_PUBLIC}/models`, {
      headers: { authorization: `Bearer ${capyApiKey}`, accept: 'application/json' },
      signal: AbortSignal.timeout(20_000),
    })
    if (!response.ok) {
      throw new CapyError('upstream_error', `Capy 模型目录读取失败（HTTP ${response.status}）`)
    }
    const body = (await response.json()) as Record<string, unknown>
    items = Array.isArray(body) ? body : (Array.isArray(body.items) ? body.items : [])
  }
  const rows: ModelRow[] = []
  const seen = new Set<string>()
  for (const item of Array.isArray(items) ? items : []) {
    if (!item || typeof item !== 'object') continue
    const raw = item as Record<string, unknown>
    const row = modelRow(raw)
    if (!row.id || seen.has(row.id)) continue
    if (!row.free) continue
    if (row.unusable) continue
    seen.add(row.id)
    rows.push(row)
  }
  // Ads-supported free models (from /models `ads === true`, else the known list).
  for (const extra of EXTRA_FREE_MODELS) {
    if (seen.has(extra.id)) continue
    seen.add(extra.id)
    rows.push({
      id: extra.id,
      name: extra.name || extra.id,
      ownedBy: extra.id.includes('/') ? extra.id.split('/')[0] : 'capy',
      free: true,
      unusable: '',
    })
  }
  // Free models first (ads first), then stable by id within the group.
  rows.sort((a, b) => (a.free === b.free ? a.id.localeCompare(b.id) : (a.free ? -1 : 1)))
  return rows
}


export { appRequest, ADS_MODEL_IDS, REASONING_MODES, FREE_MODEL_IDS }

