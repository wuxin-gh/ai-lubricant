// 快捷入口 URL 校验（纯函数，零依赖，方便离线测试）。
//
// 安全口径：
// * 只接受普通 http(s) 网页入口；
// * 拒绝 URL userinfo（user:pass@host）、fragment（# 里常带 token / pairing 凭据）、
//   明显带 token / secret / pairing / auth 等字样的查询参数；
// * 拒绝任何包含 orca://pair 的能力凭据；
// * 快照只展示 origin，完整 URL 仅在用户手势点击「打开」时按需取回。

const MAX_URL_LENGTH = 2048

const SENSITIVE_PARAM_SUFFIX =
  /(token|secret|password|passwd|pairing|authorization|apikey|privatekey|accesskey|signature|credential|session|jwt|bearer|vkey|ticket|otp)$/
const SENSITIVE_PARAM_EXACT = new Set(['code', 'auth', 'key', 'sig', 'pair', 'pwd', 'keyid', 'pass', 'secretkey'])

function isSensitiveParamName(name: string): boolean {
  const normalized = name.toLowerCase().replace(/[^a-z0-9]/g, '')
  if (!normalized) return false
  if (SENSITIVE_PARAM_EXACT.has(normalized)) return true
  return SENSITIVE_PARAM_SUFFIX.test(normalized)
}

function looksLikePairingCredential(value: string): boolean {
  let decoded = value
  try {
    decoded = decodeURIComponent(value)
  } catch {
    // 保持原值检查
  }
  return /orca:\/\/pair/i.test(decoded) || /(?:^|[?&])pairing=/i.test(decoded)
}

export type ShortcutUrlCheck =
  | { ok: true; url: string; origin: string }
  | { ok: false; message: string }

/** 校验并规范化一个快捷入口 URL；失败信息不包含完整 URL（避免回显潜在凭据）。 */
export function validateShortcutUrl(raw: string): ShortcutUrlCheck {
  const input = typeof raw === 'string' ? raw.trim() : ''
  if (!input) return { ok: false, message: '链接不能为空' }
  if (input.length > MAX_URL_LENGTH) return { ok: false, message: '链接过长（超过 2048 字符）' }
  if (/[\s\u0000-\u001f\u007f]/.test(input)) {
    return { ok: false, message: '链接不能包含空白或控制字符' }
  }
  if (input.includes('#')) {
    return { ok: false, message: '链接不能带 # 片段（fragment 常包含能力凭据 / token）' }
  }
  if (/orca:\/\/pair/i.test(input)) {
    return { ok: false, message: '快捷入口不能保存 Orca 配对链接（含能力凭据）' }
  }
  let parsed: URL
  try {
    parsed = new URL(input)
  } catch {
    return { ok: false, message: '不是合法的 URL（需要 http:// 或 https:// 开头）' }
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    return { ok: false, message: '只支持 http:// 或 https:// 链接' }
  }
  if (parsed.username || parsed.password) {
    return { ok: false, message: '链接不能包含用户名或密码（userinfo）' }
  }
  if (!parsed.hostname) return { ok: false, message: '链接缺少主机名' }
  if (parsed.hash) {
    return { ok: false, message: '链接不能带 # 片段（fragment 常包含能力凭据 / token）' }
  }
  for (const [name, value] of parsed.searchParams.entries()) {
    if (isSensitiveParamName(name)) {
      return { ok: false, message: `链接参数「${name.slice(0, 24)}」疑似携带 token / 密钥 / 配对凭据，已拒绝保存` }
    }
    if (looksLikePairingCredential(value)) {
      return { ok: false, message: '链接参数里包含 Orca 配对凭据，已拒绝保存' }
    }
  }
  // raw 里也可能用分号等非标准 query 分隔藏参数，统一对整串再做一次凭据检查。
  if (looksLikePairingCredential(input)) {
    return { ok: false, message: '链接包含 Orca 配对凭据，已拒绝保存' }
  }
  return { ok: true, url: parsed.toString(), origin: parsed.origin }
}

/** 从已保存的 URL 取 origin（异常/损坏数据返回空串，不抛错）。 */
export function shortcutOrigin(url: string): string {
  try {
    const parsed = new URL(url)
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return ''
    return parsed.origin
  } catch {
    return ''
  }
}
