// ModelScope 创空间 OpenAPI 的薄封装（worker 侧，Node 20+ 原生 fetch，零依赖）。
//
// 对应仓库里的 `user_platform/studio_api.py`：端点、信封、错误文案口径与它保持一致，
// 但插件不能 import 仓库的 Python，所以这里只移植插件用到的子集：
//
//   GET    /users/me                          账号（owner）
//   GET    /studios                           列表
//   POST   /studios                           创建
//   GET    /studios/{owner}/{repo}            详情（runtime.status / host）
//   POST   …/deploy                           上线 / 唤醒（可重复调）
//   POST   …/stop                             停止
//   GET    …/logs/{type}                      构建 / 运行日志
//   GET/PATCH …/settings                      设置（含 visibility）
//   GET/POST/PUT/DELETE …/secrets             密文变量（网关令牌的落点）
//   GET    /studios/hardware                  硬件档位（匿名可读）
//
// 两个踩过的坑（与 studio_api.py 一致，别再踩）：
// * 前缀是 `/openapi/v1`，不是站点内部接口 `/api/v1`——后者只认浏览器 Cookie。
// * 密文变量写入后 value 永不再返回，所以令牌必须由调用方在写之前留底。

export const OPENAPI_BASE = 'https://modelscope.cn/openapi/v1'

/** 列表端点的 data 形状：`{studios, total_count, …}`。其它端点的 data 直接是对象。 */
export type Json = Record<string, unknown>

export class ModelScopeError extends Error {
  status: number
  code: string

  constructor(message: string, status = 0, code = '') {
    super(message)
    this.name = 'ModelScopeError'
    this.status = status
    this.code = code
  }
}

export interface HttpRequest {
  method: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
  path: string
  token?: string
  query?: Record<string, string | number>
  body?: unknown
}

export interface HttpResponse {
  status: number
  body: unknown
}

/** 注入点：测试替换成假实现；生产用 fetch。 */
export type HttpFn = (request: HttpRequest) => Promise<HttpResponse>

const TIMEOUT_MS = 30_000

function redact(text: string, token: string): string {
  const out = (text || '').trim()
  return (token ? out.split(token).join('***') : out).slice(0, 400)
}

export const fetchHttp: HttpFn = async ({ method, path, token, query, body }) => {
  const url = new URL(OPENAPI_BASE + path)
  for (const [key, value] of Object.entries(query ?? {})) {
    url.searchParams.set(key, String(value))
  }
  const headers: Record<string, string> = { Accept: 'application/json' }
  if (token) headers.Authorization = `Bearer ${token}`
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), TIMEOUT_MS)
  try {
    const response = await fetch(url, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal
    })
    const text = await response.text()
    let parsed: unknown = null
    try {
      parsed = text ? JSON.parse(text) : null
    } catch {
      parsed = text
    }
    return { status: response.status, body: parsed }
  } catch (error) {
    const reason = error instanceof Error ? `${error.name}: ${error.message}` : String(error)
    throw new ModelScopeError(
      `连接 modelscope.cn 失败（${reason}）。请检查本机网络能否访问 https://modelscope.cn。`
    )
  } finally {
    clearTimeout(timer)
  }
}

/**
 * 调一次 OpenAPI，成功返回信封里的 `data`。
 *
 * 信封：`{success: true, data, request_id}` 或 `{success: false, code, message}`。
 * 错误统一抛 ModelScopeError，消息里带 ModelScope 自己的 code —— 它比我们编的准确。
 */
export async function call(http: HttpFn, request: HttpRequest): Promise<Json> {
  const token = (request.token ?? '').trim()
  const response = await http({ ...request, token })
  const payload = response.body
  const isObject = payload !== null && typeof payload === 'object' && !Array.isArray(payload)
  if (!isObject) {
    const raw = typeof payload === 'string' ? payload : JSON.stringify(payload ?? '')
    throw new ModelScopeError(
      `ModelScope 返回了非 JSON 响应（HTTP ${response.status}）：${redact(raw, token)}`,
      response.status
    )
  }
  const record = payload as Json
  const failed = record.success === false || response.status >= 400
  if (failed) {
    const code = String(record.code ?? '')
    const detail = redact(String(record.message ?? ''), token)
    if (code === 'InvalidAuthentication' || response.status === 401) {
      throw new ModelScopeError(
        `ModelScope 拒绝了这个访问令牌（${detail || code}）。请在「ModelScope 个人中心 → 访问令牌」确认令牌有效。`,
        response.status,
        code
      )
    }
    if (response.status === 404 || code === 'NotFound' || code === 'StudioNotFound') {
      throw new ModelScopeError(
        `创空间不存在（${detail || code}）。请确认 owner / 名称正确。`,
        response.status,
        code
      )
    }
    throw new ModelScopeError(
      `ModelScope 返回错误（HTTP ${response.status} ${code}）：${detail}`,
      response.status,
      code
    )
  }
  const data = record.data
  return data !== null && typeof data === 'object' && !Array.isArray(data) ? (data as Json) : {}
}

export interface Me {
  username: string
  nickname: string
}

export async function whoami(http: HttpFn, token: string): Promise<Me> {
  const data = await call(http, { method: 'GET', path: '/users/me', token })
  const username = String(data.username ?? '').trim()
  if (!username) {
    throw new ModelScopeError('无法从访问令牌解析出用户名（创空间 owner）。请确认令牌有效。')
  }
  return { username, nickname: String(data.nickname ?? '').trim() }
}

export interface StudioSummary {
  id: string
  owner: string
  repoName: string
  displayName: string
  description: string
  visibility: string
  sdkType: string
  host: string
  lastModified: string
  hardware: string
  status: string
  errorMessage: string
}

/** 把列表 / 详情返回的 studio 对象归一。详情多带 `runtime`，列表没有。 */
export function normalizeStudio(raw: Json, fallbackOwner = ''): StudioSummary {
  const runtime = (raw.runtime ?? {}) as Json
  const active = (runtime.active_config ?? raw.active_config ?? {}) as Json
  const owner = String(raw.owner ?? fallbackOwner)
  const repoName = String(raw.repo_name ?? '')
  return {
    id: String(raw.id ?? (owner ? `${owner}/${repoName}` : repoName)),
    owner,
    repoName,
    displayName: String(raw.display_name ?? repoName),
    description: String(raw.description ?? ''),
    visibility: String(raw.visibility ?? ''),
    sdkType: String(raw.sdk_type ?? ''),
    host: String(raw.host ?? active.host ?? ''),
    lastModified: String(raw.last_modified ?? ''),
    hardware: String(active.hardware ?? raw.hardware ?? ''),
    status: String(runtime.status ?? active.status ?? ''),
    errorMessage: String(runtime.error_message ?? '').slice(0, 500)
  }
}

export async function listStudios(
  http: HttpFn,
  token: string,
  owner: string,
  pageSize = 50
): Promise<StudioSummary[]> {
  const data = await call(http, {
    method: 'GET',
    path: '/studios',
    token,
    query: { owner, page_number: 1, page_size: Math.min(pageSize, 50) }
  })
  const rows = Array.isArray(data.studios) ? data.studios : []
  return rows.filter((row): row is Json => row !== null && typeof row === 'object').map((row) => normalizeStudio(row, owner))
}

export async function getStudio(http: HttpFn, token: string, owner: string, repo: string): Promise<StudioSummary> {
  const data = await call(http, {
    method: 'GET',
    path: `/studios/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}`,
    token
  })
  return normalizeStudio(data, owner)
}

export interface CreateStudioBody {
  owner: string
  repoName: string
  displayName?: string
  description?: string
  visibility?: string
  hardware?: string
}

export async function createStudio(http: HttpFn, token: string, body: CreateStudioBody): Promise<Json> {
  const requestBody: Json = {
    owner: body.owner,
    repo_name: body.repoName,
    sdk_type: 'docker',
    visibility: body.visibility || 'protected'
  }
  if (body.displayName) requestBody.display_name = body.displayName
  if (body.description) requestBody.description = body.description
  if (body.hardware) requestBody.hardware = body.hardware
  return call(http, { method: 'POST', path: '/studios', token, body: requestBody })
}

export async function deploy(http: HttpFn, token: string, owner: string, repo: string): Promise<Json> {
  return call(http, {
    method: 'POST',
    path: `/studios/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/deploy`,
    token
  })
}

export async function stop(http: HttpFn, token: string, owner: string, repo: string): Promise<Json> {
  return call(http, {
    method: 'POST',
    path: `/studios/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/stop`,
    token
  })
}

export async function updateSettings(
  http: HttpFn,
  token: string,
  owner: string,
  repo: string,
  body: Json
): Promise<Json> {
  return call(http, {
    method: 'PATCH',
    path: `/studios/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/settings`,
    token,
    body
  })
}

export async function getLogs(
  http: HttpFn,
  token: string,
  owner: string,
  repo: string,
  logType: 'build' | 'run',
  pageSize = 200
): Promise<string[]> {
  const data = await call(http, {
    method: 'GET',
    path: `/studios/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/logs/${logType}`,
    token,
    query: { page_num: 1, page_size: Math.min(pageSize, 500) }
  })
  const logs = Array.isArray(data.logs) ? data.logs : []
  return logs.map((line) => String(line))
}

/** 密文变量：只返回 key，value 永不再返回。 */
export async function listSecretKeys(http: HttpFn, token: string, owner: string, repo: string): Promise<string[]> {
  const data = await call(http, {
    method: 'GET',
    path: `/studios/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/secrets`,
    token
  })
  const items = Array.isArray(data.secrets) ? data.secrets : []
  return items
    .filter((item): item is Json => item !== null && typeof item === 'object')
    .map((item) => String(item.key ?? ''))
    .filter(Boolean)
}

/**
 * 写一个密文变量（幂等）：先列 key，存在走 PUT、不存在走 POST。
 * spec 没有 upsert 语义，同一个 key 重复 POST 会失败。
 */
export async function setSecret(
  http: HttpFn,
  token: string,
  owner: string,
  repo: string,
  key: string,
  value: string,
  description = ''
): Promise<void> {
  const existing = await listSecretKeys(http, token, owner, repo)
  const path = `/studios/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/secrets`
  const body: Json = { key, value }
  if (description) body.description = description
  await call(http, { method: existing.includes(key) ? 'PUT' : 'POST', path, token, body })
}

export async function deleteSecret(
  http: HttpFn,
  token: string,
  owner: string,
  repo: string,
  key: string
): Promise<void> {
  await call(http, {
    method: 'DELETE',
    path: `/studios/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/secrets`,
    token,
    body: { key }
  })
}

export interface HardwareItem {
  name: string
  resourceType: string
  free: boolean
  cpu: number | null
  memory: number | null
  gpu: number
  specLabel: string
  supported: boolean
}

/**
 * 硬件档位。免费档只回 name/resource_type，规格从 name 里解析（`2v-cpu-8g-mem`、`xgpu-a10-24g`），
 * 解析不出来就少显示，不瞎猜（与 studio_api.describe_hardware 同口径）。
 */
export function describeHardware(item: Json): HardwareItem {
  const name = String(item.name ?? '').trim()
  const resourceType = String(item.resource_type ?? '').toLowerCase()
  const intOf = (value: unknown): number | null => {
    const parsed = Number.parseInt(String(value ?? ''), 10)
    return Number.isFinite(parsed) ? parsed : null
  }
  let cpu = intOf(item.cpu)
  let memory = intOf(item.memory)
  let gpu = intOf(item.gpu)
  if (cpu === null) {
    const match = /(\d+)v(?=-|$)/.exec(name)
    if (match) cpu = Number.parseInt(match[1], 10)
  }
  if (memory === null) {
    const match = /(\d+)g-mem/.exec(name)
    if (match) memory = Number.parseInt(match[1], 10)
  }
  if (gpu === null) gpu = /gpu/i.test(name) ? 1 : 0
  const parts: string[] = []
  if (cpu) parts.push(`${cpu} vCPU`)
  if (memory) parts.push(`${memory} GB 内存`)
  if (gpu) parts.push(`${gpu} × GPU`)
  const supported = Array.isArray(item.supported_sdk_types)
    ? (item.supported_sdk_types as unknown[]).map(String).includes('docker')
    : true
  return {
    name,
    resourceType: resourceType || 'free',
    free: resourceType !== 'paid',
    cpu,
    memory,
    gpu,
    specLabel: parts.join(' · ') || name,
    supported
  }
}

export async function listHardware(http: HttpFn, token: string): Promise<HardwareItem[]> {
  const data = await call(http, {
    method: 'GET',
    path: '/studios/hardware',
    token,
    query: { sdk_type: 'docker' }
  })
  const items = Array.isArray(data.hardware) ? data.hardware : []
  return items.filter((item): item is Json => item !== null && typeof item === 'object').map(describeHardware)
}

export const STUDIO_STATUS_LABELS: Record<string, string> = {
  Initialized: '已初始化',
  Building: '构建中',
  BuildFailed: '构建失败',
  Deploying: '部署中',
  DeployFailed: '部署失败',
  Running: '运行中',
  Stopping: '停止中',
  Stopped: '已停止',
  Duplicating: '复制中',
  Sleeping: '休眠中'
}

export const SLEEPING_STATES = new Set(['Sleeping', 'Stopped'])
export const IN_FLIGHT_STATES = new Set(['Building', 'Deploying', 'Stopping', 'Duplicating'])
export const FAILED_STATES = new Set(['BuildFailed', 'DeployFailed'])

/**
 * 卡片按钮的分支：运行中 / 休眠停止 / 构建部署停止中 / 失败 / 其它。
 * 面板按它决定主按钮是「打开」还是「唤醒」，以及 deploy 文案是「重新部署」还是「唤醒」。
 */
export type StatusCategory = 'running' | 'sleeping' | 'in_flight' | 'failed' | 'other'

export function statusCategory(status: string): StatusCategory {
  if (status === 'Running') return 'running'
  if (IN_FLIGHT_STATES.has(status)) return 'in_flight'
  if (SLEEPING_STATES.has(status) || status === 'Initialized') return 'sleeping'
  if (FAILED_STATES.has(status)) return 'failed'
  return 'other'
}

export function statusLabel(status: string): string {
  return STUDIO_STATUS_LABELS[status] ?? (status || '未知')
}

/** 体验页地址：`host` 可能是不带 scheme 的域名，也可能已经是完整 URL。 */
export function publicUrl(host: string): string {
  const raw = (host || '').trim().replace(/\/+$/, '')
  if (!raw) return ''
  if (/^https?:\/\//i.test(raw)) return raw
  return `https://${raw}`
}
