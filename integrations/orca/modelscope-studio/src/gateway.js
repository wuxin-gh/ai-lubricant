#!/usr/bin/env node
'use strict'
// 创空间鉴权网关：容器里唯一监听 0.0.0.0:7860 的进程。
//
// 为什么必须有它：创空间 `protected` 可见性的体验页对外公开（任何人都能打开 7860），
// 我们没有 NPS 之类的中继，只能直连公网地址——所以 7860 前面必须有一道只认随机令牌的门。
//
// 它做三件事：
//   1. 分流：**先按路径决定走哪个上游**（见 routeRequest()）。两种上游的鉴权是分层的：
//        · orcad（远端 Orca，`both` 的 `/orca*` / 单模板 `orca` 的根路径）—— **不过网关令牌门**。
//          Orca 原生客户端配对时连的是配对链接里的 endpoint（`wss://<域>/orca`），它不发浏览器
//          Cookie / Bearer，之前让它在网关 401 就是「远端 Orca 配对连不上」的根因。orcad 自己用
//          配对码里的 deviceToken/publicKey（随机秘密）鉴权，这一层由它承担。
//        · ttyd（网页终端，`both` / 单模板 `ttyd` 的其余所有路径）—— **必须过网关令牌门**。
//          令牌只能来自创空间密文变量 `ORCA_GATEWAY_TOKEN`；缺省时一律拒绝（fail closed）。
//   2. 反代：HTTP 与 WebSocket 升级都转发到上游。流式响应边收边转（不能缓冲）。
//   3. 兜底页：`/__orca/status` 永远是公开的（nginx 不带 scheme 的 301 经 https 会循环）；
//      ttyd 的 `/` 无令牌时回登录页。
//
// ttyd 路径的令牌来源（**任意一个匹配即放行**）：`Authorization: Bearer`、`orca_gw` Cookie、
// `?token=`，外加 `Basic user:<token>` 与同源 Referer/Origin 里的 `?token=`（网页续用，见下）。
// 网页打开的防丢方案（ModelScope 边缘会把 Set-Cookie 改写成 SameSite=None; Partitioned，
// 浏览器不一定回传）：Cookie 仍是首选；另外经 `?token=` 打开 `/?token=…` 时**直接 200 返回终端页**
// 而不是 302，并在这次响应里用 `SameSite=None; Secure` 落 `orca_gw`，页面里的子资源请求靠 Cookie
// 或从 Referer / `?token=` 续用通过令牌门——这样不依赖单一 Cookie 回传也能稳定打开、刷新。
import crypto from 'node:crypto'
import fs from 'node:fs'
import http from 'node:http'
import https from 'node:https'
import net from 'node:net'

const PORT = Number(process.env.ORCA_GATEWAY_PORT || 7860)
// 容器里必须是 0.0.0.0（平台从外部探 7860）；本机跑单测时用 ORCA_GATEWAY_HOST=127.0.0.1。
const HOST = process.env.ORCA_GATEWAY_HOST || '0.0.0.0'
const LISTEN = `${HOST}:${PORT}`
const TEMPLATE =
  process.env.ORCA_STUDIO_TEMPLATE === 'ttyd'
    ? 'ttyd'
    : process.env.ORCA_STUDIO_TEMPLATE === 'both'
      ? 'both'
      : 'orca'
// both 模式：同一容器同时跑 ttyd（网页终端）与 orcad（远端 Orca），按路径在同一个 7860 分流。
const BOTH = TEMPLATE === 'both'
const TTYD_UPSTREAM = process.env.ORCA_GATEWAY_TTYD_UPSTREAM || '127.0.0.1:7681'
const ORCA_UPSTREAM = process.env.ORCA_GATEWAY_ORCA_UPSTREAM || '127.0.0.1:6768'
// 单模板模式只有一个上游；both 模式下 `/` 及非 /orca 路径走 ttyd（网页终端），`/orca*` 走 orcad。
const UPSTREAM =
  process.env.ORCA_GATEWAY_UPSTREAM || (TEMPLATE === 'ttyd' ? '127.0.0.1:7681' : '127.0.0.1:6768')
const COOKIE = 'orca_gw'
const TOKEN_TTL_SEC = 30 * 24 * 3600
// 心跳状态文件：entrypoint 里的守护循环每 30s 刷新一次 mtime，用来看上游是否还在。
const HEARTBEAT_FILE = process.env.ORCA_GATEWAY_HEARTBEAT || '/tmp/orca-gateway-upstream.alive'
const HEARTBEAT_TTYD = process.env.ORCA_GATEWAY_HEARTBEAT_TTYD || '/tmp/orca-gateway-ttyd.alive'
const HEARTBEAT_ORCA = process.env.ORCA_GATEWAY_HEARTBEAT_ORCA || '/tmp/orca-gateway-orca.alive'

function readToken() {
  const raw = String(process.env.ORCA_GATEWAY_TOKEN || '').trim()
  // 令牌至少 16 字符；太短等于没有。只打长度不打内容。
  return raw.length >= 16 ? raw : ''
}

/** 常量时间比较：避免用响应时间猜令牌。 */
function tokenMatches(candidate) {
  const expected = readToken()
  if (!expected || !candidate) return false
  const a = Buffer.from(String(candidate))
  const b = Buffer.from(expected)
  if (a.length !== b.length) return false
  return crypto.timingSafeEqual(a, b)
}

function parseCookies(header) {
  const out = {}
  if (!header) return out
  for (const part of String(header).split(';')) {
    const index = part.indexOf('=')
    if (index < 0) continue
    const key = part.slice(0, index).trim()
    const raw = part.slice(index + 1).trim()
    try {
      out[key] = decodeURIComponent(raw)
    } catch {
      // 畸形 Cookie 值（如 `orca_gw=%E0%A4%A`）会让 decodeURIComponent 抛异常；脏输入不该打挂网关。
      out[key] = raw
    }
  }
  return out
}

/**
 * 从请求里收集所有候选令牌（不校验）。**不按优先级只取一个**：ModelScope 的边缘网关
 * 会在每个请求上注入它自己的 `Authorization: Bearer <平台 token>`，如果只取第一个候选，
 * 用户通过 Cookie / `?token=` 带进来的令牌就会被这个注入头盖掉，导致永远校验失败。
 * 所以这里把三种来源都收进来，只要**任意一个**匹配即可。
 *
 * 另外两条「续用」来源，专治浏览器里 Cookie 不回传（ModelScope 边缘会改写 Set-Cookie）：
 *   · Referer / Origin 里的 `?token=`：页面是以 `/?token=…` 直出的，页面里的子资源（fetch
 *     `/token`、WebSocket `/ws`）由浏览器自动带上 Referer（fetch）或 Origin（WS，见 ttyd 前端
 *     `wsUrl = location.origin + path + '/ws' + location.search` 取不到 `?token=` 时的回退）。
 *     只接受**同源** Referer（避免别的站点拿 Referer 里别人的令牌来试探）；令牌本身必须完全命中。
 *   · `Basic user:<token>`：ttyd 的 `/ws` 用浏览器原生 WebSocket，带不了自定义头，只能靠
 *     `wss://user:<token>@host/ws` 喂一个 Basic；网关在令牌命中的前提下把它换成 ttyd 的 Basic。
 */
function candidateTokens(req, url) {
  const out = []
  const auth = String(req.headers.authorization || '')
  const bearer = /^Bearer\s+(.+)$/i.exec(auth)
  if (bearer) out.push(bearer[1].trim())
  const basic = /^Basic\s+(.+)$/i.exec(auth)
  if (basic) {
    try {
      const decoded = Buffer.from(basic[1].trim(), 'base64').toString('utf8')
      const colon = decoded.indexOf(':')
      if (colon >= 0) out.push(decoded.slice(colon + 1))
    } catch {
      // 畸形 Basic 只是不贡献候选。
    }
  }
  const cookie = parseCookies(req.headers.cookie)[COOKIE]
  if (cookie) out.push(cookie)
  const queryToken = url.searchParams.get('token')
  if (queryToken) out.push(queryToken)
  const refererToken = tokenFromSameOriginUrl(req, req.headers.referer)
  if (refererToken) out.push(refererToken)
  const originToken = tokenFromSameOriginUrl(req, req.headers.origin)
  if (originToken) out.push(originToken)
  return out
}

/** 从同源的 Referer / Origin 里取 `?token=`；跨源一律不看（防止把别人的令牌借来试探）。 */
function tokenFromSameOriginUrl(req, value) {
  if (!value) return ''
  try {
    const origin = new URL(String(value))
    if (!sameHost(req, origin.host)) return ''
    return origin.searchParams.get('token') || ''
  } catch {
    return ''
  }
}

/** 与请求的 Host 同源判断：边缘把 Host 改写过时拿 x-forwarded-host 兜底。 */
function sameHost(req, host) {
  if (!host) return false
  const expected = String(req.headers['x-forwarded-host'] || req.headers.host || '')
  if (!expected) return false
  return expected.toLowerCase() === String(host).toLowerCase()
}

/** 返回第一个与配置令牌匹配的候选；没有匹配返回空串。 */
function matchedToken(req, url) {
  const expected = readToken()
  if (!expected) return ''
  for (const candidate of candidateTokens(req, url)) {
    if (tokenMatches(candidate)) return candidate
  }
  return ''
}

const UNAUTHORIZED_HTML = `<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>需要访问令牌</title>
<style>
  :root{color-scheme:light dark}
  body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0f172a;color:#e2e8f0;
       font:15px/1.7 -apple-system,"PingFang SC","Segoe UI",sans-serif}
  .card{max-width:420px;padding:28px 32px;border-radius:14px;background:#1e293b;box-shadow:0 10px 30px rgba(0,0,0,.35)}
  h1{font-size:18px;margin:0 0 10px}
  p{font-size:13px;color:#94a3b8;margin:0 0 8px}
  code{color:#7dd3fc;font-family:ui-monospace,Menlo,monospace}
</style></head>
<body><div class="card">
  <h1>需要访问令牌</h1>
  <p>这个创空间前面有一道鉴权网关。请在 Orca 插件「ModelScope 创空间」面板里复制
     <b>带令牌的访问地址</b>（形如 <code>/?token=…</code>）打开，或用
     <code>Authorization: Bearer &lt;令牌&gt;</code> 访问。</p>
  <p>令牌由插件生成，只出现在创空间密文变量与插件本地账本里。</p>
</div></body></html>`

function upstreamAlive(file = HEARTBEAT_FILE) {
  try {
    const stat = fs.statSync(file)
    return Date.now() - stat.mtimeMs < 120_000
  } catch {
    return false
  }
}

/**
 * both 模式的路径分流：
 *   `/orca` 前缀（HTTP）与其下的 WebSocket → orcad（远端 Orca，orcad 没有 web client，主要给
 *     orca 客户端配对/连接；其 WS 服务不校验路径，任意路径的 upgrade 都能收）；
 *   其余路径（`/`、ttyd 静态资源、`/ws`）→ ttyd（网页终端）。
 * 返回 { upstream, kind, path }：path 是转发给上游的路径（`/orca` 前缀会被剥掉）。
 */
function routeToTtyd() {
  return { upstream: BOTH ? TTYD_UPSTREAM : UPSTREAM, kind: 'ttyd', path: null }
}

function isOrcaPath(pathname) {
  return pathname === '/orca' || pathname.startsWith('/orca/')
}

/** 把 `/orca/xxx` 剥成 `/xxx`，`/orca` 归成 `/`（orcad 的 WS/HTTP 都在根路径上）。 */
function stripOrcaPrefix(pathname) {
  const stripped = pathname.replace(/^\/orca(?=\/|$)/, '')
  return stripped === '' ? '/' : stripped
}

/**
 * 决定一个请求/升级走哪个上游。
 * 单模板模式：永远走那一个上游，路径原样。
 * both 模式：`/orca` 前缀 → orcad（剥前缀）；其余 → ttyd（路径原样）。
 *
 * kind 就是「这层网关要不要过令牌门」的依据：只有 `ttyd` 过；`orca` 交给 orcad 自己的配对鉴权。
 */
function routeRequest(url) {
  if (BOTH && isOrcaPath(url.pathname)) {
    return {
      upstream: ORCA_UPSTREAM,
      kind: 'orca',
      path: `${stripOrcaPrefix(url.pathname)}${url.search || ''}`
    }
  }
  return { upstream: BOTH ? TTYD_UPSTREAM : UPSTREAM, kind: BOTH ? 'ttyd' : TEMPLATE, path: null }
}

/**
 * 浏览器请求里带着的 `?token=`：本次 URL 上的算数；页面是从 `/?token=…` 直出的，页面里的
 * 子资源请求靠 Referer 带回同一个令牌（见 candidateTokens）。护栏（都 **不** 打印令牌值）：
 *   · `token` 本身必须是合法令牌形状（只允许 `[A-Za-z0-9._~-]`），拒绝换行/CRLF 注入；
 *   · 只往**同一个上游**转（ttyd 与 orcad 不共用令牌：往 orcad 带 ttyd 的网关令牌等于把手里的
 *     凭据多递给一个不需要它的进程；往 ttyd 带 orcad 的配对码也同理）。
 */
const TOKEN_SHAPE = /^[A-Za-z0-9._~-]{16,512}$/

/**
 * 把网页入口的 `?token=` 续带到子资源请求上。返回要拼到转发路径后的 query（已编码，可为空串）。
 */
function passthroughQuery(req, url, route) {
  const fromUrl = url.searchParams.get('token')
  const fromReferer = tokenFromSameOriginUrl(req, req.headers.referer)
  const token = fromUrl || fromReferer || ''
  if (!token || !TOKEN_SHAPE.test(token)) return ''
  // 只在「上游本来就是这一个」时续带：both 的 ttyd 路径（不带 /orca）才续 ttyd 令牌。
  if (route.kind !== 'ttyd') return ''
  const params = url.searchParams
  const kept = []
  for (const [key, value] of params) {
    if (key === 'token') continue
    kept.push(`${encodeURIComponent(key)}=${encodeURIComponent(value)}`)
  }
  kept.push(`token=${encodeURIComponent(token)}`)
  return kept.join('&')
}

/** 首页（ttyd 的 `/` 或 `/index.html`）：浏览器式打开时是「页面本身」。 */
function isTtydPage(pathname) {
  return pathname === '/' || pathname === '/index.html'
}

function page(title, body) {
  return `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>${title}</title>
<style>body{margin:0;font:15px/1.7 -apple-system,"PingFang SC",sans-serif;background:#0f172a;color:#e2e8f0;display:grid;place-items:center;min-height:100vh}
.card{max-width:520px;padding:24px 28px;border-radius:14px;background:#1e293b}code{color:#7dd3fc}</style></head>
<body><div class="card"><h1 style="font-size:18px;margin:0 0 10px">${title}</h1>${body}</div></body></html>`
}

function send(res, status, type, body, extraHeaders = {}) {
  res.writeHead(status, { 'Content-Type': type, 'Cache-Control': 'no-store', ...extraHeaders })
  res.end(body)
}

/** 模板 B 的 `/`（无令牌）：直接把 ttyd 登录页反代出来，体验和单层验证时一样。 */
function proxyToUpstreamUnauthed(req, res) {
  const upstream = BOTH ? TTYD_UPSTREAM : UPSTREAM
  // 登录页不把浏览器带来的 `?token=` 转给 ttyd（那份 cred 只在网关校验）。
  const path = (req.url || '/').split('?')[0] || '/'
  const target = new URL(`http://${upstream}${path}`)
  // ttyd 的 -W 让任意来源可连：页面与 WS 都从网关这一层进来，Origin 是公网域名，
  // ttyd 默认只接受同源——这里把 Origin 改写成看门狗预置的 origin 白名单里的值。
  const headers = { ...req.headers }
  headers.host = upstream
  const proxy = http.request(
    { hostname: target.hostname, port: target.port, path: target.pathname + target.search, method: req.method, headers },
    (upstreamResponse) => {
      res.writeHead(upstreamResponse.statusCode || 502, upstreamResponse.headers)
      upstreamResponse.pipe(res)
    }
  )
  proxy.on('error', () => send(res, 502, 'text/html; charset=utf-8', page('上游未就绪', '<p>网页终端还在启动，请稍后刷新。</p>')))
  req.pipe(proxy)
}

function handle(req, res) {
  const url = new URL(req.url || '/', 'http://gateway.local')

  // 健康检查永远公开：它只回「网关活着 + 上游状态」，不含任何秘密。
  if (url.pathname === '/__orca/status') {
    const body = {
      ok: true,
      gateway: 'orca-modelscope-studio',
      template: TEMPLATE,
      upstream: UPSTREAM,
      upstreamAlive: BOTH ? upstreamAlive(HEARTBEAT_TTYD) && upstreamAlive(HEARTBEAT_ORCA) : upstreamAlive(),
      authConfigured: Boolean(readToken()),
      listening: LISTEN
    }
    if (BOTH) {
      // both 模式：两个上游分开探测，任何一个挂了都能从状态里看出来。
      body.upstreams = {
        ttyd: { upstream: TTYD_UPSTREAM, alive: upstreamAlive(HEARTBEAT_TTYD) },
        orca: { upstream: ORCA_UPSTREAM, alive: upstreamAlive(HEARTBEAT_ORCA) }
      }
    }
    send(res, 200, 'application/json; charset=utf-8', JSON.stringify(body))
    return
  }

  // 诊断端点（公开、**不含任何秘密值**）：只回「网关实际收到了什么」的布尔/计数，
  // 便于排查平台边缘是否把 ?token= / Cookie 吞掉（值一律不回显，只回有没有）。
  if (url.pathname === '/__orca/diag') {
    const cookies = parseCookies(req.headers.cookie)
    const authHeader = String(req.headers.authorization || '')
    const authScheme = /^\s*([A-Za-z]+)\s/.exec(authHeader)?.[1]?.toLowerCase() || ''
    send(
      res,
      200,
      'application/json; charset=utf-8',
      JSON.stringify({
        path: url.pathname,
        hasQueryToken: url.searchParams.has('token'),
        queryKeyCount: [...url.searchParams.keys()].length,
        hasOrcaCookie: Object.prototype.hasOwnProperty.call(cookies, COOKIE),
        cookieCount: Object.keys(cookies).length,
        hasAuthorization: Boolean(authHeader),
        authScheme,
        hasXStudioToken: Boolean(req.headers['x-studio-token'])
      })
    )
    return
  }

  if (!readToken()) {
    send(res, 503, 'text/html; charset=utf-8', page('网关未配置令牌', '<p><code>ORCA_GATEWAY_TOKEN</code> 缺失或过短，网关拒绝服务（fail closed）。请在创空间密文变量里补齐后重新部署。</p>'))
    return
  }

  // ── 先分流，再决定要不要过令牌门 ──
  const route = routeRequest(url)

  // orcad（远端 Orca）：**不过网关令牌门**，直接透传给 orcad，由它自己的配对鉴权
  // （配对码里的 deviceToken + publicKey）兜底。Orca 原生客户端配对时连的就是这里的 endpoint
  // （`wss://<域>/orca`），它不带浏览器 Cookie；在这里拦令牌就是「远端 Orca 配对连不上」的根因。
  if (route.kind === 'orca') {
    proxyHttp(req, res, url, route)
    return
  }

  // ── 以下是 ttyd（网页终端）路径：必须过网关令牌门（fail closed）──
  const matched = matchedToken(req, url)
  const authorized = Boolean(matched)

  // 网页入口 `/?token=<正确>`：**直接 200 返回终端页**（302 种 Cookie 依赖浏览器回传 Cookie，
  // 而 ModelScope 边缘会改写 Set-Cookie；直出不依赖这一点）。地址栏里的 `?token=` 保留，
  // 页面里的子资源请求靠 Referer / `?token=` 续用（见 candidateTokens / passthroughQuery）。
  if (route.kind === 'ttyd' && isTtydPage(url.pathname) && url.searchParams.has('token')) {
    if (authorized) {
      proxyHttp(req, res, url, route, { matched })
      return
    }
    // 浏览器打开带**错**令牌的地址：明确告诉他是令牌不对，而不是回 ttyd 登录页
    //（那会让人以为还需要再输一次密码）。
    send(res, 401, 'text/html; charset=utf-8', UNAUTHORIZED_HTML)
    return
  }

  if (!authorized) {
    if (url.pathname === '/') {
      // 无令牌的 `/`：透传 ttyd 登录页，体验与单层验证一致。
      proxyToUpstreamUnauthed(req, res)
      return
    }
    res.writeHead(401, { 'WWW-Authenticate': 'Bearer realm="orca-studio"', 'Content-Type': 'text/plain; charset=utf-8' })
    res.end('401 Unauthorized: 需要令牌（Authorization: Bearer / Cookie orca_gw / ?token=）\n')
    return
  }

  proxyHttp(req, res, url, route, { matched })
}

function ttydBasicAuth() {
  const password = String(process.env.ORCA_TTYD_PASSWORD || '')
  if (!password) return ''
  return `Basic ${Buffer.from(`orca:${password}`).toString('base64')}`
}

function upstreamLabel(kind) {
  if (kind === 'ttyd') return '网页终端'
  if (kind === 'orca') return 'orcad'
  return '上游'
}

function proxyHttp(req, res, url, route = routeRequest(url), opts = {}) {
  const upstream = route.upstream
  // 路径：both 的 `/orca*` 用剥完前缀的路径；ttyd 路径在「网页入口直出」时把 `?token=` 续给上游
  // （ttyd 前端的 `/ws?token=…` 靠这个读到，网页里 fetch `/token` 也靠它续命）。
  let path = route.path ?? req.url
  if (opts.matched) {
    const query = passthroughQuery(req, url, route)
    if (query) {
      if (route.path) {
        // route.path 形如 `/foo?x=1`，已经带 query：替换 token 即可。
        const [p, existing = ''] = route.path.split('?')
        const kept = existing
          .split('&')
          .filter((pair) => pair && !/^token=/.test(pair))
        kept.push(`token=${encodeURIComponent(opts.matched)}`)
        path = `${p}?${kept.join('&')}`
      } else {
        const p = String(req.url || '/').split('?')[0] || '/'
        path = `${p}?${query}`
      }
    }
  }
  const headers = { ...req.headers }
  // 上游只认自己的 Host；保留协议头给 orca serve / ttyd 判断对外 scheme。
  headers.host = upstream
  headers['x-forwarded-host'] = String(req.headers.host || '')
  headers['x-forwarded-proto'] = String(req.headers['x-forwarded-proto'] || 'https')
  // 模板 B（含 both 下走 ttyd 的请求）：ModelScope 边缘会把客户端发来的任何 Authorization（包括
  // Basic）改写成它自己的 `Bearer <平台 token>`，所以 ttyd 的 `-c` Basic 认证从公网永远过不去。
  // 这里在**已经通过网关令牌校验**之后，由网关替浏览器补上 ttyd 的 Basic 凭据（密码来自创空间
  // 密文，只在本机进程里）。未带网关令牌的 `/` 走的是 proxyToUpstreamUnauthed，**不注入**。
  if (route.kind === 'ttyd') {
    const basic = ttydBasicAuth()
    if (basic) headers.authorization = basic
  } else if (route.kind === 'orca') {
    // both 模式下 `/orca*` 走 orcad：清掉边缘注入的 Bearer，避免 orcad 把它当成配对凭据。
    delete headers.authorization
  }
  // 网页入口直出（`/?token=…` 200）：除了让上游（ttyd）也看清这个请求，还要给**浏览器**落一个
  // 非 Secure、SameSite=None 的 `orca_gw` Cookie。ModelScope 边缘会把 Set-Cookie 改写成
  // `SameSite=None; Partitioned`(CHIPS)，可能不回传；但只要能在**本次响应**里落下去、后续同站
  // 子资源能带回来，就比单一 302 稳。同时把 Referer/Origin 续令牌作为另一条路（见 candidateTokens）。
  const pageEntry = route.kind === 'ttyd' && opts.matched && isTtydPage(url.pathname) && url.searchParams.has('token') && req.method === 'GET'
  const setCookies = []
  if (pageEntry) {
    // 只落在本网关的页面上（ttyd 在根），Path=/；SameSite=None 必须配 Secure 才被大多数浏览器
    // 接受在 https 页面里发送——这里边缘是 https，带上 Secure 更稳（本地 http 单测不校验）。
    setCookies.push(`${COOKIE}=${encodeURIComponent(opts.matched)}; Path=/; Max-Age=${TOKEN_TTL_SEC}; HttpOnly; SameSite=None; Secure`)
  }
  const proxy = http.request(
    { hostname: upstream.split(':')[0], port: Number(upstream.split(':')[1] || 80), path, method: req.method, headers },
    (upstreamResponse) => {
      const responseHeaders = { ...upstreamResponse.headers }
      if (setCookies.length) {
        // 合并上游可能已有的 Set-Cookie，避免互相覆盖。
        const existingSetCookie = responseHeaders['set-cookie']
        responseHeaders['set-cookie'] = [
          ...(Array.isArray(existingSetCookie) ? existingSetCookie : existingSetCookie ? [existingSetCookie] : []),
          ...setCookies
        ]
      }
      // 上游的重定向指向它自己（127.0.0.1:6768 或 :7681），换回公开域名，避免把内网地址暴露给浏览器。
      const location = responseHeaders.location
      if (typeof location === 'string') {
        responseHeaders.location = location
          .replace(`http://${upstream}`, '')
          .replace(`https://${upstream}`, '')
          .replace(/^http:\/\/127\.0\.0\.1:\d+/, '')
          .replace(/^https?:\/\/0\.0\.0\.0:\d+/, '')
      }
      res.writeHead(upstreamResponse.statusCode || 502, responseHeaders)
      upstreamResponse.pipe(res)
    }
  )
  proxy.on('error', () => {
    if (!res.headersSent) {
      send(res, 502, 'text/html; charset=utf-8', page('服务尚未就绪', `<p>上游 <code>${upstreamLabel(route.kind)}</code> 还没起来，请稍后刷新，或在插件面板查看构建/运行日志。</p>`))
    } else {
      res.destroy()
    }
  })
  req.pipe(proxy)
}

// ── WebSocket 升级 ──────────────────────────────────────────────────────────
// 终端 / orcad 的实时通道都靠它。鉴权与 HTTP 同口径；之后原样双向拷字节，
// 不解析帧——网关只负责放行。
const server = http.createServer(handle)

server.on('upgrade', (req, socket, head) => {
  const fail = (status, text) => {
    socket.write(`HTTP/1.1 ${status}\r\nConnection: close\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: ${Buffer.byteLength(text)}\r\n\r\n${text}`)
    socket.destroy()
  }
  const url = new URL(req.url || '/', 'http://gateway.local')
  // 与 HTTP 同一套路径分流：both 模式下 `/orca*` 的 WS 去 orcad（剥前缀），其余去 ttyd。
  // **令牌门只对 ttyd 路径**：orcad 的 WebSocket 由它自己的配对鉴权负责（Orca 客户端配对时
  // 连 `wss://<域>/orca`，不带浏览器 Cookie）。
  const route = routeRequest(url)
  if (route.kind !== 'orca') {
    if (!readToken()) return fail('503 Service Unavailable', 'gateway: token not configured')
    if (!matchedToken(req, url)) return fail('401 Unauthorized', 'gateway: token required')
  }
  const upstream = route.upstream
  // WS 路径：orcad 用剥完前缀的路径（它的 WS 不校验路径）；ttyd 用根 `/ws`，并把网页入口的
  // `?token=` 续过去（ttyd 前端 `wsUrl` 读 `location.search` 里的 token，网页刷新/直出后都靠它）。
  let wsPath = route.path ? route.path.split('?')[0] : req.url
  if (route.kind === 'ttyd') {
    const query = passthroughQuery(req, url, route)
    const bare = String(req.url || '/').split('?')[0] || '/'
    wsPath = query ? `${bare}?${query}` : bare
  }
  const [hostname, portText] = upstream.split(':')
  const wsBasic = route.kind === 'ttyd' ? ttydBasicAuth() : ''
  const upstreamSocket = net.connect(Number(portText || 80), hostname, () => {
    const lines = [`${req.method} ${wsPath} HTTP/1.1`]
    let wroteAuth = false
    for (let i = 0; i < req.rawHeaders.length; i += 2) {
      const name = req.rawHeaders[i]
      const value = req.rawHeaders[i + 1]
      const lower = name.toLowerCase()
      if (lower === 'host') {
        lines.push(`Host: ${upstream}`)
      } else if (lower === 'origin') {
        // 上游（ttyd / orcad）按 Origin 判同源；公网域名与上游都不同源，改写成上游自己的 origin。
        lines.push(`Origin: http://${upstream}`)
      } else if (lower === 'authorization' && wsBasic) {
        // 同 HTTP：边缘把客户端 Authorization 换成了它自己的 Bearer；网关令牌已校验通过，这里改回 ttyd 的 Basic。
        lines.push(`Authorization: ${wsBasic}`)
        wroteAuth = true
      } else if (lower === 'authorization' && route.kind === 'orca') {
        // both 模式 `/orca*` 的 WS 去 orcad：清掉边缘注入的 Bearer。
        continue
      } else {
        lines.push(`${name}: ${value}`)
      }
    }
    if (wsBasic && !wroteAuth) lines.push(`Authorization: ${wsBasic}`)
    lines.push(`X-Forwarded-Proto: https`, `X-Forwarded-Host: ${req.headers.host || ''}`)
    upstreamSocket.write(lines.join('\r\n') + '\r\n\r\n')
    if (head && head.length) upstreamSocket.write(head)
    upstreamSocket.pipe(socket)
    socket.pipe(upstreamSocket)
  })
  upstreamSocket.on('error', () => fail('502 Bad Gateway', 'gateway: upstream unavailable'))
  socket.on('error', () => upstreamSocket.destroy())
  upstreamSocket.on('close', () => socket.destroy())
  socket.on('close', () => upstreamSocket.destroy())
})

/** 监听就绪后告诉守护循环「网关已经占住 7860」。 */
function touchReady() {
  try {
    fs.writeFileSync(process.env.ORCA_GATEWAY_READY_FILE || '/tmp/orca-gateway.ready', String(Date.now()))
  } catch {
    // 状态文件只是排障用，写不了不影响服务。
  }
}

server.listen(PORT, HOST, () => {
  touchReady()
  const upstreams = BOTH ? `/ → ${TTYD_UPSTREAM}, /orca → ${ORCA_UPSTREAM}` : UPSTREAM
  console.log(`[gateway] listening on ${LISTEN} (template=${TEMPLATE}, upstream=${upstreams})`)
})

// 网关是容器入口的看门人：上游挂了它必须把自己也拉起来，否则创空间被判「运行错误」。
// 所以任何未捕获异常都打日志后退出，由 entrypoint 的循环重启自己（1 秒后退出，避免热循环）。
for (const exitEvent of ['uncaughtException', 'unhandledRejection']) {
  process.on(exitEvent, (error) => {
    console.error(`[gateway] fatal ${exitEvent}:`, error && error.stack ? error.stack : error)
    setTimeout(() => process.exit(1), 1000)
  })
}
