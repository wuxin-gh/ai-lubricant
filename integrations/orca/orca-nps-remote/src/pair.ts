// 生成 Orca 配对链接：封装 `orca pair --address <域名:端口> --json`。
//
// 关键约束：
// * `orca pair` 的输出含配对能力凭据（拿到链接的人即可控制远程 Orca）：只在主人主动点击时调用，
//   返回值不落 storage、不写日志、不进快照；
// * `--address` 的端口必须与该隧道实际暴露的 serverPort 完全一致（否则 endpoint 指错）；
// * 解析同时兼容 JSON 输出（真实 `{ ok, result }` 封装）与人类可读输出；
// * 不自行拼造网页链接：CLI 没给 webClientUrl 就返回空串，由 service 失败关闭（fail-closed）。

export interface PairRunResult {
  code: number
  stdout: string
  stderr: string
}

/** 注入点：测试替换成假实现；生产用 child_process 跑 `orca pair`。 */
export type PairRunner = (args: string[], options: { timeoutMs: number }) => Promise<PairRunResult>

export interface PairDevice {
  deviceId: string
  name: string
  scope: string
  pairedAt: number | null
  lastSeenAt: number | null
}

/** 解析 `orca pair devices --json`，只返回设备元数据，不返回配对能力凭据。 */
export function parsePairDevicesOutput(raw: string): { ok: boolean; devices: PairDevice[]; message: string } {
  const text = String(raw ?? '')
  const candidates = [text.trim(), ...text.split(/\r?\n/).map((line) => line.trim())]
  for (const candidate of candidates) {
    if (!candidate.startsWith('{')) continue
    try {
      const parsed = JSON.parse(candidate) as Record<string, unknown>
      if (parsed.ok === false) continue
      const nested = parsed.result && typeof parsed.result === 'object' && !Array.isArray(parsed.result)
        ? (parsed.result as Record<string, unknown>)
        : parsed
      const rawDevices = nested.devices
      if (!Array.isArray(rawDevices)) continue
      const devices: PairDevice[] = []
      for (const item of rawDevices) {
        if (!item || typeof item !== 'object' || Array.isArray(item)) continue
        const row = item as Record<string, unknown>
        const deviceId = typeof row.deviceId === 'string' ? row.deviceId.trim() : ''
        if (!deviceId) continue
        devices.push({
          deviceId: deviceId.slice(0, 160),
          name: typeof row.name === 'string' && row.name.trim() ? row.name.trim().slice(0, 120) : '未命名设备',
          scope: typeof row.scope === 'string' && row.scope.trim() ? row.scope.trim().slice(0, 40) : 'unknown',
          pairedAt: typeof row.pairedAt === 'number' && Number.isFinite(row.pairedAt) ? row.pairedAt : null,
          lastSeenAt: typeof row.lastSeenAt === 'number' && Number.isFinite(row.lastSeenAt) ? row.lastSeenAt : null
        })
      }
      return { ok: true, devices, message: '' }
    } catch {
      // 继续尝试逐行 JSON；不透传原始输出。
    }
  }
  return { ok: false, devices: [], message: '无法解析 Orca 已配对设备列表' }
}

const PAIRING_URL_RE = /orca:\/\/pair\?[^\s"'<>]+/
const WEB_URL_RE = /https?:\/\/[^\s"'<>]*web-index\.html[^\s"'<>]*/i
const ENDPOINT_RE = /wss?:\/\/[^\s"'<>]+/i

function pickString(obj: Record<string, unknown>, keys: string[]): string {
  for (const key of keys) {
    const value = obj[key]
    if (typeof value === 'string' && value.trim()) return value.trim()
  }
  return ''
}

/** 从顶层 JSON 里挑出「真的承载配对字段」的对象：优先 `result`、其次 `pairing`、最后顶层。 */
function pickPairingObject(parsed: Record<string, unknown>): Record<string, unknown> {
  for (const key of ['result', 'pairing']) {
    const nested = parsed[key]
    if (nested && typeof nested === 'object' && !Array.isArray(nested)) {
      return nested as Record<string, unknown>
    }
  }
  return parsed
}

export interface ParsedPairing {
  ok: boolean
  message: string
  pairingUrl: string
  webClientUrl: string
  endpoint: string
}

/** 解析 `orca pair --json`（或人类可读）输出。不自行拼造 webClientUrl。 */
export function parsePairOutput(raw: string): ParsedPairing {
  const text = String(raw ?? '')
  const empty: ParsedPairing = { ok: false, message: '', pairingUrl: '', webClientUrl: '', endpoint: '' }

  // 先尝试整体或逐行 JSON。
  const jsonCandidates: string[] = []
  const trimmed = text.trim()
  if (trimmed.startsWith('{')) jsonCandidates.push(trimmed)
  for (const line of text.split(/\r?\n/)) {
    const l = line.trim()
    if (l.startsWith('{') && l.endsWith('}')) jsonCandidates.push(l)
  }
  for (const candidate of jsonCandidates) {
    try {
      const parsed = JSON.parse(candidate) as Record<string, unknown>
      if (parsed.ok === false) continue
      // 真实 `orca pair --json` 的输出是 `{ ok, id, result: { pairingUrl, endpoint, webClientUrl, deviceId } }`；
      // 老版本/其它封装可能把实际数据放在 `pairing` 子对象里，或平铺在顶层。三种都认。
      const pairing = pickPairingObject(parsed)
      const pairingUrl = pickString(pairing, ['pairingUrl', 'pairing_url', 'url', 'pairingCode', 'code'])
      const webClientUrl = pickString(pairing, ['webClientUrl', 'webClientURL', 'webUrl', 'web_url'])
      const endpoint = pickString(pairing, ['endpoint', 'wsEndpoint', 'ws_endpoint'])
      if (pairingUrl) {
        return {
          ok: true,
          message: '',
          pairingUrl,
          webClientUrl,
          endpoint: endpoint || endpointFromPairing(pairingUrl)
        }
      }
    } catch {
      // 不是 JSON，继续。
    }
  }

  // 人类可读输出兜底。
  const pairingUrl = (text.match(PAIRING_URL_RE) ?? [''])[0]
  const webClientUrl = (text.match(WEB_URL_RE) ?? [''])[0]
  const endpoint = (text.match(ENDPOINT_RE) ?? [''])[0]
  if (pairingUrl) {
    return {
      ok: true,
      message: '',
      pairingUrl,
      webClientUrl,
      endpoint: endpoint || endpointFromPairing(pairingUrl)
    }
  }
  return empty
}

/** 从 `orca://pair?...` 的查询串里解析出 endpoint（部分格式里带 endpoint）。 */
export function endpointFromPairing(pairingUrl: string): string {
  const query = pairingUrl.includes('?') ? pairingUrl.slice(pairingUrl.indexOf('?') + 1) : ''
  for (const pair of query.split('&')) {
    const [key, value = ''] = pair.split('=')
    if (key === 'endpoint' || key === 'url' || key === 'ws') {
      try {
        return decodeURIComponent(value)
      } catch {
        return value
      }
    }
  }
  return ''
}

/** 校验生成的 endpoint 端口是否与给定端口一致（防 --address 端口与实际暴露端口不一致）。 */
export function endpointPort(endpoint: string): number | null {
  try {
    const url = new URL(endpoint.replace(/^ws/, 'http'))
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return null
    const port = Number(url.port || (url.protocol === 'https:' ? 443 : 80))
    return Number.isInteger(port) && port > 0 ? port : null
  } catch {
    return null
  }
}

function normalizeHost(host: string): string {
  let out = String(host ?? '').trim().toLowerCase()
  if (out.startsWith('[') && out.endsWith(']')) out = out.slice(1, -1)
  return out
}

/** 取 endpoint 的主机（不含端口），非法返回空串。 */
export function endpointHost(endpoint: string): string {
  try {
    const url = new URL(endpoint.replace(/^ws/, 'http'))
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return ''
    return normalizeHost(url.hostname)
  } catch {
    return ''
  }
}

/** endpoint 是否确实指向给定的 host:port。返回空串表示一致，否则是不一致原因。 */
export function endpointMismatch(endpoint: string, expectedHost: string, expectedPort: number): string {
  const port = endpointPort(endpoint)
  if (port === null) return '缺少有效端口'
  const host = endpointHost(endpoint)
  if (!host) return '缺少有效主机'
  if (host !== normalizeHost(expectedHost)) return '主机与隧道地址不一致'
  if (port !== expectedPort) return `端口 ${port} 与隧道端口 ${expectedPort} 不一致`
  return ''
}

/**
 * 校验 CLI 返回的 webClientUrl 确实指向本次暴露的 host:port，且带 web-index.html#pairing= 片段。
 * 返回空串表示通过，否则返回原因（原因里不回显链接内容）。
 */
export function validateWebClientUrl(webClientUrl: string, expectedHost: string, expectedPort: number): string {
  const raw = String(webClientUrl ?? '').trim()
  if (!raw) return '缺少网页链接'
  let url: URL
  try {
    url = new URL(raw)
  } catch {
    return '网页链接格式非法'
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return '网页链接不是 http(s)'
  if (url.username || url.password) return '网页链接包含用户信息'
  if (normalizeHost(url.hostname) !== normalizeHost(expectedHost)) return '网页链接主机与隧道地址不一致'
  const port = Number(url.port || (url.protocol === 'https:' ? 443 : 80))
  if (port !== expectedPort) return `网页链接端口 ${port} 与隧道端口 ${expectedPort} 不一致`
  if (url.pathname !== '/web-index.html') return '网页链接路径不是 /web-index.html'
  if (url.search) return '网页链接不应带查询参数'
  if (!url.hash.startsWith('#pairing=')) return '网页链接缺少 #pairing= 片段'
  const encoded = url.hash.slice('#pairing='.length)
  if (!encoded) return '网页链接的 pairing 片段为空'
  let decoded = ''
  try {
    decoded = decodeURIComponent(encoded)
  } catch {
    return '网页链接的 pairing 片段编码非法'
  }
  if (!decoded.startsWith('orca://pair?')) return '网页链接的 pairing 片段不是 orca 配对链接'
  return ''
}
