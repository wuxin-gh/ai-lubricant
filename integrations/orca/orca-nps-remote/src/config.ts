// 配置校验 + npc 配置文件（ini）生成 + 脱敏。纯函数，零依赖，方便离线测试。
//
// 安全口径：
// * nps 域名只允许合法主机名 / IPv4 / 方括号 IPv6，拒绝换行、分号、方括号注入；
// * 端口为 1..65535 的整数；
// * 生成的 ini 不允许任何字段带入换行 / `\r` / `\0`，section 名只由白名单字符组成且有唯一性；
// * `redact` 把 vkey 从任意文本里抹掉（日志、stderr、错误信息都过一遍）。

/** IPv4（宽松但拒绝越界/前导零歧义交给 URL 不需要）：数字点分四段 0-255。 */
export function isIPv4(host: string): boolean {
  const parts = host.split('.')
  if (parts.length !== 4) return false
  return parts.every((part) => /^\d{1,3}$/.test(part) && Number(part) <= 255)
}

/** 合法主机名（RFC 1123 风格，允许单标签内网名，允许尾点）。 */
export function isHostname(host: string): boolean {
  if (!host || host.length > 253) return false
  const trimmed = host.endsWith('.') ? host.slice(0, -1) : host
  if (!trimmed || trimmed.length > 253) return false
  const labels = trimmed.split('.')
  return labels.every((label) => /^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$/.test(label))
}

/** 合法 IPv6（含方括号剥离后的形态），用 Node 的 net.isIP 同口径的宽松检查。 */
export function isIPv6(raw: string): boolean {
  const host = raw.startsWith('[') && raw.endsWith(']') ? raw.slice(1, -1) : raw
  if (!host.includes(':')) return false
  // 只允许十六进制、冒号、点（内嵌 IPv4）
  if (!/^[0-9a-fA-F:.]+$/.test(host)) return false
  if ((host.match(/::/g) ?? []).length > 1) return false
  const parts = host.split(':')
  // 粗略校验：至少 2 段，非空段 <= 4 hex，:: 展开后 <= 8 段
  if (parts.length === 0) return false
  if (!host.includes('::') && parts.length !== 8) return false
  if (host.includes('::') && parts.length > 9) return false
  return parts.every((part) => part === '' || /^[0-9a-fA-F]{1,4}$/.test(part) || isIPv4(part))
}

/**
 * 校验并归一 nps 服务端域名/IP。
 * 返回 `{ ok: true, host }`（去空白、去 scheme、去尾斜杠、去 `:port`），否则 `{ ok: false, message }`。
 */
export function normalizeDomain(raw: string): { ok: true; host: string } | { ok: false; message: string } {
  let host = (raw ?? '').trim()
  if (!host) return { ok: false, message: 'NPS 域名不能为空' }
  // 去掉 http(s):// 与路径
  host = host.replace(/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//, '')
  host = host.split('/')[0] ?? ''
  // 去掉末尾的 :port（保留 IPv6 的方括号结构）
  if (host.startsWith('[')) {
    const end = host.indexOf(']')
    if (end === -1) return { ok: false, message: 'IPv6 地址缺少右方括号' }
    host = host.slice(0, end + 1)
  } else if (/:\d+$/.test(host)) {
    host = host.slice(0, host.lastIndexOf(':'))
  }
  host = host.trim()
  if (!host) return { ok: false, message: 'NPS 域名不能为空' }
  if (host.startsWith('[')) {
    // IPv6：方括号结构由 isIPv6 校验，允许内部冒号；先排空白/换行/反斜杠。
    if (/[\s\r\n\0\\]/.test(host)) return { ok: false, message: 'NPS 域名包含非法字符' }
    if (!isIPv6(host)) return { ok: false, message: 'NPS 域名不是合法的 IPv6 地址' }
    return { ok: true, host }
  }
  if (/[\s;=\[\]\r\n\0\\]/.test(host)) return { ok: false, message: 'NPS 域名包含非法字符' }
  if (isIPv4(host)) return { ok: true, host }
  if (isHostname(host)) return { ok: true, host }
  return { ok: false, message: 'NPS 域名不是合法的域名或 IP' }
}

/** 端口必须是 1..65535 的整数（接受字符串数字）。 */
export function parsePort(raw: unknown): number | null {
  if (typeof raw === 'number') {
    return Number.isInteger(raw) && raw >= 1 && raw <= 65535 ? raw : null
  }
  if (typeof raw === 'string') {
    const trimmed = raw.trim()
    if (!/^\d{1,5}$/.test(trimmed)) return null
    const value = Number(trimmed)
    return Number.isInteger(value) && value >= 1 && value <= 65535 ? value : null
  }
  return null
}

/** 校验 vkey：非空、无空白/换行/`=`/section 符号，长度上限防止塞爆。 */
export function validateVkey(raw: string): { ok: true; vkey: string } | { ok: false; message: string } {
  const vkey = (raw ?? '').trim()
  if (!vkey) return { ok: false, message: 'vkey 不能为空' }
  if (vkey.length > 256) return { ok: false, message: 'vkey 过长' }
  if (/[\s\r\n\0]/.test(vkey)) return { ok: false, message: 'vkey 不能包含空白或换行' }
  // NPS vkey 约定为标识符；\( [ ] ; 会破坏 ini 结构
  if (/[;=\[\]\\#"']/.test(vkey)) return { ok: false, message: 'vkey 包含非法字符（分号、方括号、等号、引号等）' }
  return { ok: true, vkey }
}

/** section 名只用 ASCII 字母数字、下划线、点、短横线，且不能以方括号开头/结尾。 */
export function sanitizeSectionName(id: string, serverPort: number): string {
  const cleaned = String(id ?? '')
    .replace(/[^a-zA-Z0-9_.-]/g, '')
    .replace(/^[-.]*/, '')
    .slice(0, 48)
  return cleaned || `tunnel_${serverPort}`
}

/** 把 vkey 从任意文本里抹掉（空串原样返回）。 */
export function redact(text: string, vkey: string): string {
  let out = String(text ?? '')
  if (vkey) {
    out = out.split(vkey).join('***')
    // 值里带引号/转义后的形态也一并抹掉
    out = out.split(JSON.stringify(vkey).slice(1, -1)).join('***')
  }
  return out
}

export interface NpcConfigInput {
  domain: string
  bridgePort: number
  vkey: string
  tunnels: Array<{ id: string; localHost: string; localPort: number; serverPort: number }>
}

export interface NpcConfigResult {
  ok: boolean
  message: string
  content: string
}

/**
 * 生成 npc 配置文件（配置文件模式：单进程、多条 TCP 隧道）。
 * 要求：域名/端口/vkey/每条隧道都通过校验。返回内容含 vkey，调用方负责写 0600 私有文件。
 */
export function buildNpcConfig(input: NpcConfigInput): NpcConfigResult {
  const domain = normalizeDomain(input.domain)
  if (!domain.ok) return { ok: false, message: domain.message, content: '' }
  const bridgePort = parsePort(input.bridgePort)
  if (bridgePort === null) return { ok: false, message: 'bridge 端口非法（需 1..65535）', content: '' }
  const vkey = validateVkey(input.vkey)
  if (!vkey.ok) return { ok: false, message: vkey.message, content: '' }
  if (!Array.isArray(input.tunnels) || !input.tunnels.length) return { ok: false, message: '没有启用的隧道', content: '' }

  const seenSection = new Set<string>()
  const seenServerPort = new Set<number>()
  const blocks: string[] = []
  for (const tunnel of input.tunnels) {
    const localPort = parsePort(tunnel.localPort)
    const serverPort = parsePort(tunnel.serverPort)
    if (localPort === null) return { ok: false, message: `隧道「${tunnel.id}」的本地端口非法`, content: '' }
    if (serverPort === null) return { ok: false, message: `隧道「${tunnel.id}」的服务端端口非法`, content: '' }
    if (seenServerPort.has(serverPort)) {
      return { ok: false, message: `服务端端口 ${serverPort} 冲突：多条隧道不能共用同一个 server_port`, content: '' }
    }
    seenServerPort.add(serverPort)
    const localHost = (tunnel.localHost || '127.0.0.1').trim()
    const hostCheck = normalizeDomain(localHost)
    if (!hostCheck.ok) return { ok: false, message: `隧道「${tunnel.id}」的本地地址非法`, content: '' }
    const section = sanitizeSectionName(tunnel.id, serverPort)
    if (seenSection.has(section.toLowerCase())) {
      return { ok: false, message: `隧道 section 名重复：${section}`, content: '' }
    }
    seenSection.add(section.toLowerCase())
    blocks.push(
      [
        `[${section}]`,
        'mode=tcp',
        `target_addr=${hostCheck.host.includes(':') && !hostCheck.host.startsWith('[') ? `[${hostCheck.host}]` : hostCheck.host}:${localPort}`,
        `server_port=${serverPort}`
      ].join('\n')
    )
  }

  const content = [
    '[common]',
    `server_addr=${domain.host}:${bridgePort}`,
    `vkey=${vkey.vkey}`,
    'conn_type=tcp',
    'auto_reconnection=true',
    '',
    ...blocks.flatMap((block) => [block, '']),
    ''
  ].join('\n')
  return { ok: true, message: '', content }
}

/** 把 `server_addr` 拼出来（给诊断/提示用）。 */
export function bridgeAddress(domain: string, bridgePort: number): string {
  const host = domain.includes(':') && !domain.startsWith('[') ? `[${domain}]` : domain
  return `${host}:${bridgePort}`
}

/** 公网地址（域名:服务端端口）。 */
export function remoteAddress(domain: string, serverPort: number): string {
  return bridgeAddress(domain, serverPort)
}
