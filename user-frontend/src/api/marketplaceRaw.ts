/**
 * GitHub raw 市场读取客户端（消费侧）。
 *
 * 设计要点：
 * - 仓库地址由服务端提供：运行时拉 GET /api/v1/marketplace/status（公开，不含 token），
 *   拿 owner/repo/branch。只要服务端 env.ini 配了 [marketplace]，前端零配置即可用，
 *   不需要再配一份 VITE_MARKETPLACE_* 并重新构建。
 * - 拿到仓库地址后前端直接读 GitHub raw，不经过后端转发。
 *   仓库布局：modules/<module>/index.json + items/<id>.json。
 * - 进程内 TTL 缓存（5 分钟），仿 monkeycode_compat/git_service._RepoCache 的 read-through 模式。
 *   市场挂了/限流不影响主功能：失败返回空并 console.warn，不抛。
 * - VITE_MARKETPLACE_* 仅作为可选覆盖，给「文档站/纯静态部署，没有 model-api 后端」的场景兜底；
 *   正常私有化部署不用管它。
 */

import { useEffect, useState } from "react"

// ---------- 配置 ----------

export type MarketplaceConfig = { owner: string; repo: string; branch: string; prefix: string }

const ENV_OWNER = import.meta.env.VITE_MARKETPLACE_GITHUB_OWNER as string | undefined
const ENV_REPO = import.meta.env.VITE_MARKETPLACE_GITHUB_REPO as string | undefined
const ENV_BRANCH = import.meta.env.VITE_MARKETPLACE_GITHUB_BRANCH as string | undefined
const ENV_PREFIX = (import.meta.env.VITE_MARKETPLACE_GITHUB_PATH_PREFIX as string | undefined) || "modules"

// 构建期覆盖：只有填了非占位的真实 owner/repo 才生效，否则一律走服务端 /status。
const ENV_CONFIG: MarketplaceConfig | null =
  ENV_OWNER && ENV_REPO && ENV_OWNER !== "your-org" && ENV_REPO !== "your-marketplace-repo"
    ? { owner: ENV_OWNER, repo: ENV_REPO, branch: ENV_BRANCH || "main", prefix: ENV_PREFIX }
    : null

let configPromise: Promise<MarketplaceConfig | null> | null = null

/**
 * 解析市场仓库配置。未启用/探测失败返回 null（调用方静默降级）。
 * 结果按进程缓存，多个页面并发调用只发一次请求。
 */
export function getMarketplaceConfig(): Promise<MarketplaceConfig | null> {
  if (ENV_CONFIG) return Promise.resolve(ENV_CONFIG)
  if (!configPromise) {
    // 未配置 [marketplace] 时后端不挂载该路由，这里会 404 → null → 市场入口显示未启用。
    configPromise = fetch("/api/v1/marketplace/consumer/status", { credentials: "include" })
      .then((res) => (res.ok ? res.json() : null))
      .then((data: { enabled?: boolean; verified?: boolean; owner?: string; repo?: string; branch?: string } | null) => {
        if (!data?.enabled || !data.verified || !data.owner || !data.repo) return null
        return { owner: data.owner, repo: data.repo, branch: data.branch || "main", prefix: ENV_PREFIX }
      })
      .catch(() => null)
  }
  return configPromise
}

/** 市场是否可用（运行时判定）。 */
export function isMarketplaceEnabled(): Promise<boolean> {
  return getMarketplaceConfig().then((cfg) => cfg !== null)
}

/**
 * 市场是否可用的 React 读法。返回 undefined 表示仍在探测中，
 * 页面据此区分「加载中」与「未启用」，不要一上来就显示未启用。
 */
export function useMarketplaceEnabled(): boolean | undefined {
  const [enabled, setEnabled] = useState<boolean | undefined>(undefined)
  useEffect(() => {
    let cancelled = false
    void isMarketplaceEnabled().then((ok) => { if (!cancelled) setEnabled(ok) })
    return () => { cancelled = true }
  }, [])
  return enabled
}

// ---------- 类型 ----------

export type MarketItem = {
  id: string
  module?: string
  kind?: string
  name?: string
  display_name?: string
  summary?: string
  publisher?: string
  category?: string
  tags?: string[]
  item_path?: string
  latest_version?: string
  status?: "published" | "hidden" | "draft" | "deleted"
  /** node-versions 摘要扩展字段。 */
  test_version?: boolean
  node_assets?: number
  runtime_assets?: number
}

export type MarketManifest = {
  schema?: string
  id: string
  kind?: string
  name?: string
  display_name?: string
  summary?: string
  description?: string
  publisher?: string
  category?: string
  tags?: string[]
  version?: string
  status?: string
  source_url?: string
  download_url?: string
  digest?: string
  compatibility?: { providers?: string[] }
  resource?: {
    type?: string
    transport?: string
    url?: string
    headers_schema?: Array<{ key: string; type: string; required?: boolean }>
    entry?: string
    provider?: string
    package_format?: string
    path?: string
    ref?: string
    username?: string
    password?: string
    token?: string
    source?: string
  }
  versions?: Array<{
    version?: string
    download_url?: string
    digest?: string
    released_at?: string
    notes?: string
  }>
}

export type MarketModule = "mcp" | "plugins" | "skills" | "prompts" | "channels" | "node-versions"

// ---------- 缓存 ----------

const TTL_MS = 5 * 60 * 1000
const cache = new Map<string, { expiresAt: number; value: unknown }>()
const pending = new Map<string, Promise<unknown>>()

function cacheGet<T>(key: string): T | null {
  const hit = cache.get(key)
  if (!hit) return null
  if (hit.expiresAt < Date.now()) {
    cache.delete(key)
    return null
  }
  return hit.value as T
}

function cacheSet<T>(key: string, value: T): void {
  cache.set(key, { expiresAt: Date.now() + TTL_MS, value })
}

/** 清空全部市场缓存，或只清某个模块/单条 manifest。 */
export function invalidateMarketCache(module?: MarketModule, itemId?: string): void {
  if (!module) {
    cache.clear()
    pending.clear()
    return
  }
  const keys = itemId
    ? [`manifest:${module}:${itemId}`]
    : [`idx:${module}`, `idxall:${module}`, ...Array.from(cache.keys()).filter((key) => key.startsWith(`manifest:${module}:`))]
  for (const key of keys) {
    cache.delete(key)
    pending.delete(key)
  }
}

async function deduped<T>(key: string, load: () => Promise<T>): Promise<T> {
  const existing = pending.get(key) as Promise<T> | undefined
  if (existing) return existing
  const request = load().finally(() => pending.delete(key))
  pending.set(key, request)
  return request
}

// ---------- 读取 ----------

function rawUrl(cfg: MarketplaceConfig, module: string, file: string): string {
  return `https://raw.githubusercontent.com/${cfg.owner}/${cfg.repo}/${cfg.branch}/${cfg.prefix}/${module}/${file}`
}

async function fetchJson<T>(url: string): Promise<T | null> {
  try {
    const res = await fetch(url, { cache: "no-store" })
    if (!res.ok) {
      console.warn(`[marketplace] ${url} -> HTTP ${res.status}`)
      return null
    }
    return (await res.json()) as T
  } catch (err) {
    console.warn(`[marketplace] fetch failed: ${url}`, err)
    return null
  }
}

type IndexFile = { schema?: string; module?: string; updated_at?: string; items?: MarketItem[] }

/**
 * 读取某模块索引的**全部**条目（只剔除 deleted，保留 hidden/draft）。
 * 市场管理页用这个：隐藏是可逆操作，管理员要能看到并改回 published。
 * 消费侧请用 {@link fetchMarketIndex}，它在此基础上再过滤 hidden/draft。
 * @param flush 跳过缓存强制刷新
 */
export async function fetchMarketIndexAll(module: MarketModule, flush = false): Promise<MarketItem[]> {
  const cfg = await getMarketplaceConfig()
  if (!cfg) return []
  const key = `idxall:${module}`
  if (!flush) {
    const cached = cacheGet<MarketItem[]>(key)
    if (cached) return cached
  } else {
    cache.delete(key)
  }
  return deduped(key, async () => {
    const data = await fetchJson<IndexFile>(rawUrl(cfg, module, "index.json"))
    const items = (data?.items || []).filter((it) => it.status !== "deleted")
    cacheSet(key, items)
    return items
  })
}

/**
 * 读取某模块索引，过滤掉 hidden/deleted。未配置或失败时返回 []。
 * @param flush 跳过缓存强制刷新
 */
export async function fetchMarketIndex(module: MarketModule, flush = false): Promise<MarketItem[]> {
  const items = await fetchMarketIndexAll(module, flush)
  return items.filter((it) => it.status !== "hidden" && it.status !== "deleted")
}

/**
 * 读取单个资源 manifest。未配置或失败时返回 null。
 */
export async function fetchMarketManifest(
  module: MarketModule,
  itemId: string,
  flush = false,
): Promise<MarketManifest | null> {
  const cfg = await getMarketplaceConfig()
  if (!cfg) return null
  const key = `manifest:${module}:${itemId}`
  if (!flush) {
    const cached = cacheGet<MarketManifest>(key)
    if (cached) return cached
  } else {
    cache.delete(key)
  }
  return deduped(key, async () => {
    // item 文件名：id 里的 / 替换成 .（与服务端 item_path 一致）
    const file = `items/${itemId.replaceAll("/", ".")}.json`
    const data = await fetchJson<MarketManifest>(rawUrl(cfg, module, file))
    if (data) cacheSet(key, data)
    return data
  })
}

// ---------- 映射：manifest -> 现有页面所需字段 ----------

/**
 * 把市场 manifest 映射成 MCP 市场 catalog 行（McpService 形态，供 McpServiceDialog 预填）。
 * 只填安装需要的字段，其余交给对话框默认值。
 */
export function manifestToMcpService(manifest: MarketManifest, source = "marketplace"): {
  name: string
  display_name?: string
  description?: string
  category?: string
  transport?: string
  command?: string | null
  args?: string[]
  env_template?: Record<string, string>
  url?: string | null
  version?: string
  author?: string
  docs_url?: string
  source?: string
  kind?: string
  /** 部署形态：remote->server（全局），stdio->session（会话内）。见 derive_deploy_scope 注释。 */
  deploy_scope?: "server" | "session"
} {
  const r = manifest.resource || {}
  const isRemote = r.type === "remote_mcp" || !!r.url
  return {
    name: manifest.name || manifest.id,
    display_name: manifest.display_name || manifest.name,
    description: manifest.summary || manifest.description || "",
    category: manifest.category || "custom",
    transport: isRemote ? r.transport || "sse" : "stdio",
    command: isRemote ? null : r.entry || null,
    args: [],
    env_template: {},
    url: isRemote ? r.url || null : null,
    version: manifest.version,
    author: manifest.publisher,
    docs_url: manifest.source_url,
    source,
    kind: isRemote ? "sse" : "stdio",
    deploy_scope: isRemote ? "server" : "session",
  }
}

/**
 * 把市场 manifest 映射成编辑器 NodePluginSpec wire shape（name/url/version）。
 * 选中后写进 editor.plugin_config，由 routes_editors.py 透传给 node。
 */
export function manifestToPluginSpec(manifest: MarketManifest): {
  name: string
  url: string
  version?: string
} {
  return {
    name: manifest.name || manifest.id,
    url: manifest.download_url || manifest.resource?.url || manifest.source_url || "",
    version: manifest.version,
  }
}

/**
 * 把市场 manifest 映射成编辑器 SkillSpec wire shape
 * （name/source/url/path/ref/username/password/token）。
 */
export function manifestToSkillSpec(manifest: MarketManifest): {
  name: string
  source?: string
  url?: string
  path?: string
  ref?: string
  username?: string
  password?: string
  token?: string
} {
  const r = manifest.resource || {}
  return {
    name: manifest.name || manifest.id,
    source: r.source || "github",
    url: manifest.source_url || r.url || manifest.download_url || "",
    path: r.path,
    ref: r.ref,
    username: r.username,
    password: r.password,
    token: r.token,
  }
}

/** 标记来源用，便于选择器/卡片区分本地与市场项。 */
export const MARKET_SOURCE = "marketplace"