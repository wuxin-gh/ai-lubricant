import { invalidateMarketCache } from "@/api/marketplaceRaw"

export type MarketplaceModule = "mcp" | "plugins" | "skills" | "channels" | "prompts" | "node-versions" | "mobile-versions"

export type MarketplaceItem = {
  id: string
  module?: MarketplaceModule
  kind?: string
  name?: string
  display_name?: string
  summary?: string
  publisher?: string
  category?: string
  tags?: string[]
  latest_version?: string
  status?: string
}

export type MarketplaceManifest = MarketplaceItem & {
  version?: string
  description?: string
  source_url?: string
  download_url?: string
  digest?: string
  resource?: Record<string, unknown>
  compatibility?: { providers?: string[] }
  versions?: Array<Record<string, unknown>>
  /** 下载方式：github_clone=节点直连 Git；server_mirror=优先服务端镜像下发。缺省=服务端自动。 */
  install_method?: "" | "github_clone" | "server_mirror"
  // node-versions 专属字段（顶层平铺，与服务端 validator 一致）
  component?: "node" | "agent-compose" | "editor-cli"
  platform?: "windows" | "linux" | "darwin"
  arch?: "amd64" | "arm64"
  channel?: "stable" | "beta" | "rc" | "dev"
  minimum_node_version?: string
  release_notes?: string
}

export type MarketplaceStatus = {
  /** 市场可看：仓库地址已配好。读公开仓库 raw 不需要凭据。 */
  enabled: boolean
  /** 市场可管：额外配了 github_token。只有市场管理员需要，决定管理页/导航是否出现。 */
  writable: boolean
  modules: MarketplaceModule[]
  owner?: string
  repo?: string
  branch?: string
  /** 规范化后的仓库主页地址，用于展示与跳转。 */
  repo_url?: string
}

const BASE = "/api/v1/marketplace"

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${BASE}${path}`, {
    ...init,
    credentials: "include",
    headers: { "Content-Type": "application/json", ...(init?.headers || {}) },
  })
  const text = await response.text()
  let body: any = null
  try { body = text ? JSON.parse(text) : null } catch { body = null }
  if (!response.ok) {
    const detail = body?.detail
    if (typeof detail === "object") {
      // 后端 manifest 校验失败返回 {error, errors:[...]}，把 errors 也带出去，
      // 否则调用方只看到 "manifest 校验失败" 这种空话，看不到具体哪个字段错了。
      const errs = Array.isArray(detail.errors) && detail.errors.length > 0
        ? detail.errors.map((e: unknown) => typeof e === "string" ? e : JSON.stringify(e)).join("；")
        : ""
      const head = detail.error || detail.message || JSON.stringify(detail)
      throw new Error(errs ? `${head}：${errs}` : head)
    }
    throw new Error(detail || body?.message || `HTTP ${response.status}`)
  }
  return body as T
}

export function fetchMarketplaceStatus(): Promise<MarketplaceStatus> {
  return request<MarketplaceStatus>("/status")
}

/**
 * 管理页目录读取：走服务端 ``/admin/catalog``（Contents API + 资源中心代理），
 * 不再浏览器直读 GitHub raw。管理视图保留 hidden 项（管理员要能看到并改回 published），
 * 只剔除 deleted——服务端 ``/admin/catalog`` 已按此口径返回。
 */
export async function fetchMarketplaceCatalog(module: MarketplaceModule, query = ""): Promise<{ items: MarketplaceItem[] }> {
  const data = await request<{ items: MarketplaceItem[] } & Record<string, unknown>>(
    `/admin/catalog?module=${encodeURIComponent(module)}`,
  )
  const all = Array.isArray(data?.items) ? (data.items as MarketplaceItem[]) : []
  const q = query.trim().toLowerCase()
  const rows = q ? all.filter((it) => JSON.stringify(it).toLowerCase().includes(q)) : all
  return { items: rows }
}

/** 单条 manifest：走服务端 ``/admin/items/{module}/{item}``。 */
export async function fetchMarketplaceManifest(module: MarketplaceModule, id: string): Promise<MarketplaceManifest> {
  const safe = id.replaceAll("/", ".")
  const m = await request<MarketplaceManifest>(`/admin/items/${encodeURIComponent(module)}/${encodeURIComponent(safe)}`)
  if (!m) throw new Error("市场 manifest 不存在或读取失败")
  return m
}

/** 清掉浏览器侧市场缓存（管理页刷新按钮用）。 */
export function refreshMarketplaceCache(): void {
  invalidateMarketCache()
}

export function exportMarketplace(module?: MarketplaceModule): Promise<unknown> {
  return request(`/admin/export${module ? `?module=${encodeURIComponent(module)}` : ""}`)
}

export function upsertMarketplaceItem(module: MarketplaceModule, manifest: MarketplaceManifest): Promise<unknown> {
  return request("/admin/items", { method: "POST", body: JSON.stringify({ module, manifest }) })
}

export function importMarketplace(body: unknown, mode: "merge" | "replace"): Promise<{ written: string[]; deleted: string[]; failed: Array<{ module: string; id: string; errors: string[] }>; count: number }> {
  return request("/admin/import", { method: "POST", body: JSON.stringify({ ...(body as object), mode }) })
}

export function deleteMarketplaceItem(module: MarketplaceModule, id: string, hard = false): Promise<unknown> {
  return request(`/admin/items/${encodeURIComponent(module)}/${encodeURIComponent(id.replaceAll("/", "."))}${hard ? "?hard=true" : ""}`, { method: "DELETE" })
}

export type ExportableChannel = {
  provider: string
  display_name: string
  builtin_type: string
  base_url: string
  enabled: boolean
  template_id: string
  published: boolean
}

/** 当前平台可发布为模板的渠道清单（只读基础配置，不碰账号），供多选导入弹框。 */
export function fetchExportableChannels(): Promise<{ items: ExportableChannel[] }> {
  return request("/admin/channels/exportable")
}

export type ChannelImportItemState = "pending" | "importing" | "written" | "skipped" | "failed"

export interface ChannelImportJob {
  job_id: string
  status: "queued" | "importing" | "finalizing_index" | "finalizing_marker" | "refreshing_catalog" | "done" | "failed"
  phase: string
  overwrite: boolean
  total: number
  completed: number
  current_provider: string
  written: string[]
  skipped: string[]
  failed: Array<{ provider: string; errors: string[] }>
  items: Array<{ provider: string; state: ChannelImportItemState; template_id: string; error: string }>
  error: string
  warning: string
}

export function startChannelImportJob(providers: string[], overwrite: boolean): Promise<{ job_id: string; status: string; total: number }> {
  return request("/admin/channels/import-jobs", {
    method: "POST",
    body: JSON.stringify({ providers, overwrite }),
  })
}

export function getChannelImportJob(jobId: string): Promise<ChannelImportJob> {
  return request(`/admin/channels/import-jobs/${encodeURIComponent(jobId)}`)
}

export interface ChannelBatchDeleteResult {
  ok: boolean
  phase?: string
  requested: number
  deleted: string[]
  failed: Array<{ id: string; error: string; phase: string }>
  results: Array<{ id: string; ok: boolean; error?: string; phase?: string }>
  count: number
  index_updated: boolean
  marker_updated: boolean
  catalog_refreshed: boolean
  warnings: string[]
}

export function batchDeleteChannelTemplates(ids: string[]): Promise<ChannelBatchDeleteResult> {
  return request("/admin/channels/batch-delete", {
    method: "POST",
    body: JSON.stringify({ ids }),
  })
}

/** 上传进度回调，loaded/bytes 已传，total 为 -1 表示不可测（分块编码等）。 */
export type UploadProgress = (loaded: number, total: number) => void

/**
 * 上传节点版本（二进制 + runtime tar.gz）——第①阶段：文件从前端传到服务器并暂存。
 * 用 XHR 而非 fetch，唯一原因是要拿上传进度：fetch 的 Request 拿不到上传 byte 进度，
 * XHR 的 upload.onprogress 能拿到。返回 job_id，随后前端轮询 getNodeVersionUploadJob 看第②阶段。
 */
export function uploadNodeVersion(form: FormData, onProgress?: UploadProgress): Promise<{ job_id: string }> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open("POST", `${BASE}/admin/node-versions/upload`)
    xhr.withCredentials = true
    if (onProgress) {
      xhr.upload.onprogress = (e) => onProgress(e.loaded, e.lengthComputable ? e.total : -1)
    }
    xhr.onload = () => {
      let body: any = null
      try { body = JSON.parse(xhr.responseText) } catch { body = null }
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(body?.job_id ? { job_id: body.job_id } : reject(new Error("服务器未返回 job_id")))
      } else {
        const detail = typeof body?.detail === "string" ? body.detail : JSON.stringify(body?.detail || body || `HTTP ${xhr.status}`)
        reject(new Error(detail))
      }
    }
    xhr.onerror = () => reject(new Error("网络错误：上传失败"))
    xhr.send(form)
  })
}

/** 一个文件在第②阶段的状态。 */
export type UploadFileState = "pending" | "uploading" | "done" | "failed"

/** 上传 job 的整体状态（轮询返回）。 */
export interface UploadJob {
  job_id: string
  version: string
  status: "uploading" | "to_github" | "finalizing" | "done" | "failed"
  phase: "to_server" | "to_github" | "done"
  total_files: number
  github_done: number
  error: string
  files: Array<{
    filename: string
    role: string
    platform: string
    arch: string
    size: number
    state: UploadFileState
    error: string
  }>
}

/** GET /admin/node-versions/upload/{jobId} —— 轮询第②阶段进度。 */
export async function getNodeVersionUploadJob(jobId: string): Promise<UploadJob> {
  const response = await fetch(`${BASE}/admin/node-versions/upload/${encodeURIComponent(jobId)}`, { credentials: "include" })
  const body = await response.json().catch(() => null)
  if (!response.ok) throw new Error(typeof body?.detail === "string" ? body.detail : `HTTP ${response.status}`)
  return body as UploadJob
}

/** POST /admin/node-versions/upload/{jobId}/retry —— 只补传 failed 文件。 */
export async function retryNodeVersionUpload(jobId: string): Promise<{ retried: boolean }> {
  const response = await fetch(`${BASE}/admin/node-versions/upload/${encodeURIComponent(jobId)}/retry`, { method: "POST", credentials: "include" })
  const body = await response.json().catch(() => null)
  if (!response.ok) throw new Error(typeof body?.detail === "string" ? body.detail : `HTTP ${response.status}`)
  return body
}

// ── 移动端（控制 App）版本上传：与节点同构、单 APK，复用同一套 UploadJob ──────

/**
 * 上传移动端版本（单个 Android APK）——第①阶段。与 uploadNodeVersion 同骨架，
 * 只是端点和多了 ios_store_url 字段。返回 job_id 后轮询 getMobileVersionUploadJob。
 */
export function uploadMobileVersion(form: FormData, onProgress?: UploadProgress): Promise<{ job_id: string }> {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest()
    xhr.open("POST", `${BASE}/admin/mobile-versions/upload`)
    xhr.withCredentials = true
    if (onProgress) {
      xhr.upload.onprogress = (e) => onProgress(e.loaded, e.lengthComputable ? e.total : -1)
    }
    xhr.onload = () => {
      let body: any = null
      try { body = JSON.parse(xhr.responseText) } catch { body = null }
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(body?.job_id ? { job_id: body.job_id } : reject(new Error("服务器未返回 job_id")))
      } else {
        const detail = typeof body?.detail === "string" ? body.detail : JSON.stringify(body?.detail || body || `HTTP ${xhr.status}`)
        reject(new Error(detail))
      }
    }
    xhr.onerror = () => reject(new Error("网络错误：上传失败"))
    xhr.send(form)
  })
}

/** GET /admin/mobile-versions/upload/{jobId} —— 轮询第②阶段进度。 */
export async function getMobileVersionUploadJob(jobId: string): Promise<UploadJob> {
  const response = await fetch(`${BASE}/admin/mobile-versions/upload/${encodeURIComponent(jobId)}`, { credentials: "include" })
  const body = await response.json().catch(() => null)
  if (!response.ok) throw new Error(typeof body?.detail === "string" ? body.detail : `HTTP ${response.status}`)
  return body as UploadJob
}

/** POST /admin/mobile-versions/upload/{jobId}/retry —— 只补传 failed 文件。 */
export async function retryMobileVersionUpload(jobId: string): Promise<{ retried: boolean }> {
  const response = await fetch(`${BASE}/admin/mobile-versions/upload/${encodeURIComponent(jobId)}/retry`, { method: "POST", credentials: "include" })
  const body = await response.json().catch(() => null)
  if (!response.ok) throw new Error(typeof body?.detail === "string" ? body.detail : `HTTP ${response.status}`)
  return body
}

export function rebuildMarketplaceIndex(module: MarketplaceModule): Promise<unknown> {
  return request("/admin/rebuild-index", { method: "POST", body: JSON.stringify({ module }) })
}

// ── 外部榜单候选池（Agent-Leaderboard 同步）──────────────────────────────────
// 同步进来的一律是 draft,要管理员显式点发布才对用户可见。前端只做候选池浏览 +
// 收口归类 + 触发 agent 补启动方式 + 批量发布/撤回。

export type LeaderboardModule = "mcp" | "skill" | "prompt" | "plugin"

export interface LeaderboardItem {
  id: number
  source: string
  board: string
  repo_full_name: string
  repo_url: string
  description: string
  stars: number
  forks: number
  language: string
  topics: string[]
  upstream_category: string
  use_cases: string[]
  target_module: string
  installable: boolean
  labels: string[]
  launch_spec: Record<string, unknown>
  launch_spec_status: string
  launch_spec_error: string
  status: "draft" | "published"
  published_at?: string | null
  published_by?: string
  upstream_updated_at?: string | null
  first_synced_at?: string | null
  last_synced_at?: string | null
}

export interface LeaderboardListResult {
  items: LeaderboardItem[]
  total: number
  draft_count: number
  published_count: number
}

export interface LeaderboardStatus {
  enabled: boolean
  configured: boolean
  interval_hours: number
  repo: string
  boards: string[]
  launch_agent_id: number
  last_sync: { ran_at: string; ok: boolean | null; detail: string }
  draft_count: number
  published_count: number
}

export interface LeaderboardPublishResult {
  published: number[]
  skipped: number[]
  failed: Array<{ id: number; error: string }>
  requested: number
  count: number
}

export function fetchLeaderboardItems(params: {
  board?: string
  status?: "draft" | "published"
  target_module?: LeaderboardModule
  installable?: boolean
  q?: string
  limit?: number
  offset?: number
}): Promise<LeaderboardListResult> {
  const qs = new URLSearchParams()
  if (params.board) qs.set("board", params.board)
  if (params.status) qs.set("status", params.status)
  if (params.target_module) qs.set("target_module", params.target_module)
  if (typeof params.installable === "boolean") qs.set("installable", String(params.installable))
  if (params.q) qs.set("q", params.q)
  if (params.limit) qs.set("limit", String(params.limit))
  if (params.offset) qs.set("offset", String(params.offset))
  return request<LeaderboardListResult>(`/admin/leaderboard/items?${qs}`)
}

export function fetchLeaderboardStatus(): Promise<LeaderboardStatus> {
  return request<LeaderboardStatus>("/admin/leaderboard/status")
}

/** 手动触发一次同步。仍只写草稿,不发布任何条目。 */
export function triggerLeaderboardSync(): Promise<unknown> {
  return request("/admin/leaderboard/sync", { method: "POST" })
}

/** 管理员收口归类/可安装性/标签/启动方式/上游展示字段覆盖。不含发布。 */
export function updateLeaderboardItem(
  itemId: number,
  patch: {
    target_module?: LeaderboardModule | ""
    installable?: boolean
    labels?: string[]
    /** 手改 MCP 启动方式；服务端会把 launch_spec_status 置 filled（人工已核对）。 */
    launch_spec?: Record<string, unknown>
    // 上游展示字段覆盖：写进 admin_overrides，同步不覆盖。传空=清除覆盖回落上游值。
    // repo_full_name / repo_url 不可改（条目身份），故不在此列。
    description?: string
    language?: string
    upstream_category?: string
    topics?: string[]
    use_cases?: string[]
  },
): Promise<LeaderboardItem> {
  return request(`/admin/leaderboard/items/${itemId}`, { method: "PATCH", body: JSON.stringify(patch) })
}

export function publishLeaderboardItems(ids: number[]): Promise<LeaderboardPublishResult> {
  return request<LeaderboardPublishResult>("/admin/leaderboard/publish", {
    method: "POST",
    body: JSON.stringify({ ids }),
  })
}

export function unpublishLeaderboardItems(ids: number[]): Promise<{ unpublished: number[]; count: number }> {
  return request("/admin/leaderboard/unpublish", { method: "POST", body: JSON.stringify({ ids }) })
}

/** 让配置的专用 agent 去补这条 MCP 的启动方式。产出是草稿,需人工确认再发布。 */
export function fillLeaderboardLaunchSpec(itemId: number): Promise<unknown> {
  return request(`/admin/leaderboard/items/${itemId}/fill-launch-spec`, { method: "POST" })
}
