// Per-account proxy support.
//
// Capy's device tunnel (WSS) and native SSE (fetch) both need to honor an optional
// per-account proxy. Node's global fetch/WebSocket are undici-backed; we build an
// undici ProxyAgent and pass it as the `dispatcher` option to both.
//
// undici is not a dependency of this plugin — it ships inside Orca itself. We resolve
// it lazily from the running app's resources; if it cannot be found, proxies degrade to
// a direct connection (never crash the tunnel/chat over a missing proxy helper).
import { createRequire } from 'node:module'

export type ProxyMode = 'direct' | 'network'

export interface ProxySetting {
  /** `direct` (no proxy) or `network` (route via `url`). */
  mode: ProxyMode
  /** Proxy URL, e.g. `http://127.0.0.1:7890` or `socks5://host:1080`. */
  url: string
}

export const DEFAULT_PROXY: ProxySetting = { mode: 'direct', url: '' }

type Dispatcher = unknown
type ProxyAgentCtor = new (url: string) => Dispatcher

interface UndiciLike {
  ProxyAgent: ProxyAgentCtor
}

const requireCjs = createRequire(import.meta.url)

let cachedUndici: UndiciLike | null | undefined

/** Try to locate Orca's bundled undici. Cached; `null` means "not available". */
function loadUndici(): UndiciLike | null {
  if (cachedUndici !== undefined) return cachedUndici
  cachedUndici = null
  const candidates: string[] = []
  const resources = (process as unknown as { resourcesPath?: string }).resourcesPath
  if (resources) candidates.push(`${resources}/node_modules/undici`)
  const exec = process.execPath
  if (exec) {
    candidates.push(`${exec}/../../Resources/node_modules/undici`)
    candidates.push(`${exec}/../../../Resources/node_modules/undici`)
    candidates.push(`${exec}/../../../node_modules/undici`)
  }
  candidates.push('undici')
  if (!requireCjs) return cachedUndici
  for (const candidate of candidates) {
    try {
      const mod = requireCjs(candidate) as Partial<UndiciLike>
      if (mod && typeof mod.ProxyAgent === 'function') {
        cachedUndici = { ProxyAgent: mod.ProxyAgent as ProxyAgentCtor }
        return cachedUndici
      }
    } catch {
      // Try the next candidate.
    }
  }
  return cachedUndici
}

/** Build an undici dispatcher for a proxy setting, or null for a direct connection. */
export function dispatcherFor(proxy: ProxySetting | null | undefined): Dispatcher | null {
  if (!proxy || proxy.mode !== 'network') return null
  const url = (proxy.url || '').trim()
  if (!url) return null
  const undici = loadUndici()
  if (!undici) return null
  try {
    return new undici.ProxyAgent(url)
  } catch {
    return null
  }
}

/** True when a proxy URL was configured but undici could not be loaded to honor it. */
export function proxyUnavailable(proxy: ProxySetting | null | undefined): boolean {
  if (!proxy || proxy.mode !== 'network') return false
  if (!(proxy.url || '').trim()) return false
  return loadUndici() === null
}

/** Normalize a stored proxy setting; missing/invalid values fall back to direct. */
export function normalizeProxy(raw: unknown): ProxySetting {
  if (!raw || typeof raw !== 'object') return { ...DEFAULT_PROXY }
  const rec = raw as Record<string, unknown>
  const mode: ProxyMode = rec.mode === 'network' ? 'network' : 'direct'
  const url = typeof rec.url === 'string' ? rec.url.trim() : ''
  return { mode, url }
}
