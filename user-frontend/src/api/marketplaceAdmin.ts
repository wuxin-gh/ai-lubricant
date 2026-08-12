import { fetchMarketIndexAll, fetchMarketManifest, invalidateMarketCache } from "@/api/marketplaceRaw"

export type MarketplaceModule = "mcp" | "plugins" | "skills" | "channels" | "prompts" | "node-versions"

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
      throw new Error(detail.error || detail.message || JSON.stringify(detail))
    }
    throw new Error(detail || body?.message || `HTTP ${response.status}`)
  }
  return body as T
}

export function fetchMarketplaceStatus(): Promise<MarketplaceStatus> {
  return request<MarketplaceStatus>("/status")
}

/**
 * 管理页目录读取：与资源中心市场 Tab **同源**，直接浏览器下载 GitHub raw 的
 * ``modules/<module>/index.json``（5 分钟缓存），不再走服务端 Contents API。
 * 管理视图保留 hidden 项（管理员要能看到并改回 published），所以这里不过滤 hidden。
 */
export async function fetchMarketplaceCatalog(module: MarketplaceModule, query = ""): Promise<{ items: MarketplaceItem[] }> {
  // 强制刷新一次本地缓存以保证管理页能看到刚发布的项；之后 5 分钟缓存。
  const all = await fetchMarketIndexAll(module, true)
  const q = query.trim().toLowerCase()
  const rows = q ? all.filter((it) => JSON.stringify(it).toLowerCase().includes(q)) : all
  return { items: rows as unknown as MarketplaceItem[] }
}

/** 单条 manifest：同样直读 GitHub raw。 */
export function fetchMarketplaceManifest(module: MarketplaceModule, id: string): Promise<MarketplaceManifest> {
  return fetchMarketManifest(module, id, true).then((m) => {
    if (!m) throw new Error("市场 manifest 不存在或读取失败")
    return m as unknown as MarketplaceManifest
  })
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

export function importCurrentChannelTemplates(
  providers?: string[],
): Promise<{ written: string[]; failed: Array<{ provider: string; errors: string[] }>; index_count: number }> {
  return request("/admin/channels/import-current", {
    method: "POST",
    body: JSON.stringify(providers && providers.length ? { providers } : {}),
  })
}

export async function uploadNodeVersion(form: FormData): Promise<unknown> {
  const response = await fetch(`${BASE}/admin/node-versions/upload`, { method: "POST", body: form, credentials: "include" })
  const body = await response.json().catch(() => null)
  if (!response.ok) throw new Error(typeof body?.detail === "string" ? body.detail : JSON.stringify(body?.detail || body || `HTTP ${response.status}`))
  return body
}

export function rebuildMarketplaceIndex(module: MarketplaceModule): Promise<unknown> {
  return request("/admin/rebuild-index", { method: "POST", body: JSON.stringify({ module }) })
}
