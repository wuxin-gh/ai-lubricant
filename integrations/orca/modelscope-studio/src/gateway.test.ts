// 网关单测：真起一个上游 + 真起 gateway.js 子进程，验证「无令牌 401 / 有令牌 200 / Cookie 种下 /
// WebSocket 鉴权 / 未配置令牌 fail closed」。用本机 node，不依赖 Orca。
import { assert, test } from 'orca/testing'

const ok: (value: unknown, message?: string) => asserts value = (value, message) => assert.ok(value, message ?? 'assertion failed')


// 这里用 orca/testing 的 assert（node:test 的兼容子集：equal / match / deepEqual / ok）。
import { spawn, type ChildProcess } from 'node:child_process'
import http from 'node:http'
import net from 'node:net'
import { fileURLToPath } from 'node:url'
import { existsSync } from 'node:fs'

const GATEWAY = fileURLToPath(new URL('./gateway.js', import.meta.url))
const TOKEN = 'abcdef0123456789abcdef0123456789'

function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const server = net.createServer()
    server.listen(0, '127.0.0.1', () => {
      const address = server.address()
      const port = typeof address === 'object' && address ? address.port : 0
      server.close(() => resolve(port))
    })
    server.on('error', reject)
  })
}

function waitFor(check: () => Promise<boolean>, timeoutMs = 5000): Promise<void> {
  const start = Date.now()
  return new Promise((resolve, reject) => {
    const tick = async (): Promise<void> => {
      try {
        if (await check()) return resolve()
      } catch {
        // keep trying
      }
      if (Date.now() - start > timeoutMs) return reject(new Error('timeout waiting for gateway'))
      setTimeout(() => void tick(), 50)
    }
    void tick()
  })
}

interface Res {
  status: number
  headers: http.IncomingHttpHeaders
  body: string
}

function request(port: number, path: string, headers: Record<string, string> = {}, method = 'GET'): Promise<Res> {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port, path, method, headers }, (res) => {
      let body = ''
      res.on('data', (chunk) => (body += chunk))
      res.on('end', () => resolve({ status: res.statusCode ?? 0, headers: res.headers, body }))
    })
    req.on('error', reject)
    req.end()
  })
}

/** 用原始 socket 发一次 WebSocket 握手，返回状态行。 */
function wsHandshake(port: number, path: string, headers: Record<string, string>): Promise<string> {
  return new Promise((resolve, reject) => {
    const socket = net.connect(port, '127.0.0.1', () => {
      const lines = [
        `GET ${path} HTTP/1.1`,
        'Host: 127.0.0.1',
        'Upgrade: websocket',
        'Connection: Upgrade',
        'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==',
        'Sec-WebSocket-Version: 13',
        ...Object.entries(headers).map(([k, v]) => `${k}: ${v}`)
      ]
      socket.write(lines.join('\r\n') + '\r\n\r\n')
    })
    let buffer = ''
    socket.on('data', (chunk) => {
      buffer += chunk.toString('utf8')
      if (buffer.includes('\r\n')) {
        resolve(buffer.split('\r\n')[0])
        socket.destroy()
      }
    })
    socket.on('error', reject)
    setTimeout(() => {
      if (!buffer) {
        reject(new Error('no response'))
        socket.destroy()
      }
    }, 3000)
  })
}

let upstream: http.Server
let upstreamPort = 0
let gateway: ChildProcess
let gatewayPort = 0
let closedGateway: ChildProcess
let closedPort = 0
let ttydUpstream: http.Server
let ttydUpstreamPort = 0
let ttydGateway: ChildProcess
let ttydGatewayPort = 0
// both 模式：两个上游分别代表 ttyd 与 orcad，网关按路径分流。
let bothTtydServer: http.Server
let bothTtydPort = 0
let bothOrcaServer: http.Server
let bothOrcaPort = 0
let bothGateway: ChildProcess
let bothGatewayPort = 0

test('gateway: setup', async () => {
  upstreamPort = await freePort()
  upstream = http.createServer((req, res) => {
    if (req.url === '/') {
      res.writeHead(200, { 'Content-Type': 'text/plain' })
      res.end('UPSTREAM-OK')
      return
    }
    if (req.url === '/redirect') {
      res.writeHead(302, { Location: `http://127.0.0.1:${upstreamPort}/elsewhere` })
      res.end()
      return
    }
    res.writeHead(404)
    res.end('nope')
  })
  upstream.on('upgrade', (_req, socket) => {
    socket.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: x\r\n\r\n')
    socket.end()
  })
  await new Promise<void>((resolve) => upstream.listen(upstreamPort, '127.0.0.1', resolve))

  gatewayPort = await freePort()
  gateway = spawn(process.execPath, [GATEWAY], {
    env: {
      ...process.env,
      ORCA_GATEWAY_PORT: String(gatewayPort),
      ORCA_GATEWAY_HOST: '127.0.0.1',
      ORCA_GATEWAY_UPSTREAM: `127.0.0.1:${upstreamPort}`,
      ORCA_GATEWAY_TOKEN: TOKEN,
      ORCA_GATEWAY_HEARTBEAT: '/nonexistent',
      ORCA_GATEWAY_READY_FILE: '/tmp/orca-gateway-test.ready'
    },
    stdio: ['ignore', 'pipe', 'pipe']
  })
  await waitFor(async () => (await request(gatewayPort, '/__orca/status')).status === 200)

  closedPort = await freePort()
  closedGateway = spawn(process.execPath, [GATEWAY], {
    env: {
      ...process.env,
      ORCA_GATEWAY_PORT: String(closedPort),
      ORCA_GATEWAY_HOST: '127.0.0.1',
      ORCA_GATEWAY_UPSTREAM: `127.0.0.1:${upstreamPort}`,
      ORCA_GATEWAY_TOKEN: 'short',
      ORCA_GATEWAY_HEARTBEAT: '/nonexistent',
      ORCA_GATEWAY_READY_FILE: '/tmp/orca-gateway-test.ready'
    },
    stdio: ['ignore', 'pipe', 'pipe']
  })
  await waitFor(async () => (await request(closedPort, '/__orca/status')).status === 200)

  ttydUpstreamPort = await freePort()
  ttydUpstream = http.createServer((req, res) => {
    res.writeHead(200, { 'Content-Type': 'text/plain' })
    res.end(String(req.headers.authorization || ''))
  })
  ttydUpstream.on('upgrade', (_req, socket) => {
    socket.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ttyd\r\n\r\n')
    socket.end()
  })
  await new Promise<void>((resolve) => ttydUpstream.listen(ttydUpstreamPort, '127.0.0.1', resolve))

  ttydGatewayPort = await freePort()
  ttydGateway = spawn(process.execPath, [GATEWAY], {
    env: {
      ...process.env,
      ORCA_GATEWAY_PORT: String(ttydGatewayPort),
      ORCA_GATEWAY_HOST: '127.0.0.1',
      ORCA_STUDIO_TEMPLATE: 'ttyd',
      ORCA_GATEWAY_UPSTREAM: `127.0.0.1:${ttydUpstreamPort}`,
      ORCA_GATEWAY_TOKEN: TOKEN,
      ORCA_TTYD_PASSWORD: 'secret-pass-123',
      ORCA_GATEWAY_HEARTBEAT: '/nonexistent',
      ORCA_GATEWAY_READY_FILE: '/tmp/orca-gateway-test.ready'
    },
    stdio: ['ignore', 'pipe', 'pipe']
  })
  await waitFor(async () => (await request(ttydGatewayPort, '/__orca/status')).status === 200)

  // ── both 模式 ──
  bothTtydPort = await freePort()
  bothTtydServer = http.createServer((req, res) => {
    res.writeHead(200, { 'Content-Type': 'text/plain' })
    res.end(`TTYD ${req.url} auth=${req.headers.authorization || ''}`)
  })
  bothTtydServer.on('upgrade', (req, socket) => {
    socket.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ttyd\r\n\r\n')
    socket.end(`TTYD-WS ${req.url}`)
  })
  await new Promise<void>((resolve) => bothTtydServer.listen(bothTtydPort, '127.0.0.1', resolve))

  bothOrcaPort = await freePort()
  bothOrcaServer = http.createServer((req, res) => {
    res.writeHead(200, { 'Content-Type': 'text/plain' })
    res.end(`ORCA ${req.url} auth=${req.headers.authorization || ''}`)
  })
  bothOrcaServer.on('upgrade', (req, socket) => {
    socket.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: orca\r\n\r\n')
    socket.end(`ORCA-WS ${req.url}`)
  })
  await new Promise<void>((resolve) => bothOrcaServer.listen(bothOrcaPort, '127.0.0.1', resolve))

  bothGatewayPort = await freePort()
  bothGateway = spawn(process.execPath, [GATEWAY], {
    env: {
      ...process.env,
      ORCA_GATEWAY_PORT: String(bothGatewayPort),
      ORCA_GATEWAY_HOST: '127.0.0.1',
      ORCA_STUDIO_TEMPLATE: 'both',
      ORCA_GATEWAY_TTYD_UPSTREAM: `127.0.0.1:${bothTtydPort}`,
      ORCA_GATEWAY_ORCA_UPSTREAM: `127.0.0.1:${bothOrcaPort}`,
      ORCA_GATEWAY_TOKEN: TOKEN,
      ORCA_TTYD_PASSWORD: 'secret-pass-123',
      ORCA_GATEWAY_HEARTBEAT_TTYD: '/nonexistent',
      ORCA_GATEWAY_HEARTBEAT_ORCA: '/nonexistent',
      ORCA_GATEWAY_READY_FILE: '/tmp/orca-gateway-test.ready'
    },
    stdio: ['ignore', 'pipe', 'pipe']
  })
  await waitFor(async () => (await request(bothGatewayPort, '/__orca/status')).status === 200)
})

function cleanup(): void {
  gateway?.kill()
  closedGateway?.kill()
  ttydGateway?.kill()
  bothGateway?.kill()
  upstream?.close()
  ttydUpstream?.close()
  bothTtydServer?.close()
  bothOrcaServer?.close()
}

/** WebSocket 握手后读第一段数据（上游在 101 之后立刻写的那行）。 */
function wsHandshakeBody(port: number, path: string, headers: Record<string, string>): Promise<{ status: string; body: string }> {
  return new Promise((resolve, reject) => {
    const socket = net.connect(port, '127.0.0.1', () => {
      const lines = [
        `GET ${path} HTTP/1.1`,
        'Host: 127.0.0.1',
        'Upgrade: websocket',
        'Connection: Upgrade',
        'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==',
        'Sec-WebSocket-Version: 13',
        ...Object.entries(headers).map(([k, v]) => `${k}: ${v}`)
      ]
      socket.write(lines.join('\r\n') + '\r\n\r\n')
    })
    let buffer = ''
    let status = ''
    socket.on('data', (chunk) => {
      buffer += chunk.toString('utf8')
      if (!status && buffer.includes('\r\n')) status = buffer.split('\r\n')[0]
      if (status && buffer.includes('\r\n\r\n') && buffer.includes('TTYD-WS')) {
        resolve({ status, body: buffer })
        socket.destroy()
      }
      if (status && buffer.includes('\r\n\r\n') && buffer.includes('ORCA-WS')) {
        resolve({ status, body: buffer })
        socket.destroy()
      }
    })
    socket.on('error', reject)
    setTimeout(() => {
      if (!status) {
        reject(new Error('no response'))
        socket.destroy()
      } else resolve({ status, body: buffer })
    }, 1500)
  })
}


test('无令牌：ttyd 路径业务请求 401，健康检查公开', async () => {
  const api = await request(ttydGatewayPort, '/api/anything')
  assert.equal(api.status, 401)
  assert.equal(api.headers['www-authenticate'], 'Bearer realm="orca-studio"')

  const status = await request(gatewayPort, '/__orca/status')
  assert.equal(status.status, 200)
  const parsed = JSON.parse(status.body)
  assert.equal(parsed.ok, true)
  assert.equal(parsed.authConfigured, true)
  assert.equal(parsed.upstream, `127.0.0.1:${upstreamPort}`)
  assert.equal(parsed.upstreamAlive, false)
})

test('ttyd 路径有令牌：Bearer / Cookie 都 200，代理到上游', async () => {
  const bearer = await request(ttydGatewayPort, '/terminal', { Authorization: `Bearer ${TOKEN}` })
  assert.equal(bearer.status, 200)

  const cookie = await request(ttydGatewayPort, '/terminal', { Cookie: `orca_gw=${TOKEN}` })
  assert.equal(cookie.status, 200)

  const wrong = await request(ttydGatewayPort, '/terminal', { Authorization: 'Bearer wrong-token-0123456789' })
  assert.equal(wrong.status, 401)
})

test('畸形 Cookie 值不会打挂网关：照样 401', async () => {
  // decodeURIComponent 遇到非法百分号编码会抛；脏 Cookie 只该拒绝请求，不该让网关进程出错。
  const malformed = await request(ttydGatewayPort, '/terminal', { Cookie: 'orca_gw=%E0%A4%A' })
  assert.equal(malformed.status, 401)
  // 网关仍然活着：健康检查照常 200。
  assert.equal((await request(ttydGatewayPort, '/__orca/status')).status, 200)
})

test('平台注入的 Authorization 不能盖掉 Cookie / ?token= 里的正确令牌', async () => {
  // 真机踩过：ModelScope 边缘会在每个请求上注入它自己的 `Authorization: Bearer <平台 token>`。
  // 网关若只认第一个候选（Bearer），用户 Cookie / ?token= 带来的正确令牌就被盖掉，永远 401。
  // 多种来源要「任意一个匹配即放行」。
  const viaQuery = await request(ttydGatewayPort, `/?token=${TOKEN}`, { Authorization: 'Bearer platform-injected-token' })
  assert.equal(viaQuery.status, 200)
  const viaCookie = await request(ttydGatewayPort, '/terminal', { Authorization: 'Bearer platform-injected-token', Cookie: `orca_gw=${TOKEN}` })
  assert.equal(viaCookie.status, 200)
  // 全都不对才拒绝。
  const none = await request(ttydGatewayPort, '/terminal', { Authorization: 'Bearer platform-injected-token' })
  assert.equal(none.status, 401)
})

test('网页入口 `/?token=<正确>` 直出 200（不再依赖 302 + Cookie 回传），并落 orca_gw', async () => {
  // 真机问题：ModelScope 边缘把 Set-Cookie 改写成 SameSite=None; Partitioned，浏览器直接打开后
  // 首页可能不回传 Cookie → 401。现在带对令牌的 `/` 直接 200 代理到上游。
  const response = await request(ttydGatewayPort, `/?token=${TOKEN}`)
  assert.equal(response.status, 200)
  const cookie = String(response.headers['set-cookie'] ?? '')
  assert.match(cookie, /orca_gw=/)
  assert.match(cookie, /HttpOnly/)
  assert.match(cookie, /SameSite=None/)
  assert.match(cookie, /Secure/)
  // 令牌不对：明确 401（不是 ttyd 登录页）。
  assert.equal((await request(ttydGatewayPort, '/?token=wrong-token-0123456789')).status, 401)
})

test('?token= 续用：Referer 带回令牌的子资源请求照样放行，且令牌续传给上游', async () => {
  // 浏览器直出 `/?token=…` 后，页面里的 fetch（/token）会带 Referer。
  const viaReferer = await request(ttydGatewayPort, '/token', { Referer: `http://127.0.0.1:${ttydGatewayPort}/?token=${TOKEN}` })
  assert.equal(viaReferer.status, 200)
  // 跨源 Referer 里的令牌不算数。
  const crossOrigin = await request(ttydGatewayPort, '/token', { Referer: `https://evil.example/?token=${TOKEN}` })
  assert.equal(crossOrigin.status, 401)
})

test('Basic user:<令牌> 等价于 Bearer（给浏览器原生 WebSocket 用）', async () => {
  const basic = `Basic ${Buffer.from(`orca:${TOKEN}`).toString('base64')}`
  const status = await wsHandshake(ttydGatewayPort, '/ws', { Authorization: basic })
  assert.match(status, /101/)
  const wrong = `Basic ${Buffer.from('orca:wrong-token-0123456789').toString('base64')}`
  const denied = wsHandshake(ttydGatewayPort, '/ws', { Authorization: wrong }).catch((error: Error) => error.message)
  assert.match(String(await denied), /no response|401/)
})

test('上游重定向里的内网地址被换掉', async () => {
  const response = await request(gatewayPort, '/redirect', { Authorization: `Bearer ${TOKEN}` })
  assert.equal(response.status, 302)
  assert.equal(response.headers.location, '/elsewhere')
})

test('ttyd 的 WebSocket 升级同样要令牌', async () => {
  const status = await wsHandshake(ttydGatewayPort, '/ws', { Authorization: `Bearer ${TOKEN}` })
  assert.match(status, /101/)

  const denied = wsHandshake(ttydGatewayPort, '/ws', {}).catch((error: Error) => error.message)
  assert.match(String(await denied), /no response|401/)
})

test('令牌缺失或过短：fail closed（503），不代理任何流量', async () => {
  const response = await request(closedPort, '/')
  assert.equal(response.status, 503)
  assert.match(response.body, /网关未配置令牌/)
  const status = JSON.parse((await request(closedPort, '/__orca/status')).body)
  assert.equal(status.authConfigured, false)
})

test('模板 B：网关在通过令牌校验后替浏览器补上 ttyd Basic（边缘会改写 Authorization）', async () => {
  const expected = `Basic ${Buffer.from('orca:secret-pass-123').toString('base64')}`
  // 带正确令牌的非根请求 → 网关注入 Basic 凭据到上游。
  const authorized = await request(ttydGatewayPort, '/terminal', { Cookie: `orca_gw=${TOKEN}` })
  assert.equal(authorized.status, 200)
  assert.equal(authorized.body, expected)
  // 未带令牌的 `/` → 走不注入路径，只透传（这里上游收到空 Authorization）。
  const unauthed = await request(ttydGatewayPort, '/')
  assert.equal(unauthed.status, 200)
  assert.equal(unauthed.body, '')
})

test('网关源码文件存在且随插件分发（渲染时直接读它）', () => {
  assert.equal(existsSync(GATEWAY), true)
})

// ── both 模式：/ 与 /ws → ttyd，/orca* → orcad（剥前缀），共用一个令牌 ──
test('both：状态端点分别回报 ttyd 与 orcad 两个上游', async () => {
  const status = await request(bothGatewayPort, '/__orca/status')
  assert.equal(status.status, 200)
  const parsed = JSON.parse(status.body)
  assert.equal(parsed.template, 'both')
  assert.equal(parsed.upstreams.ttyd.upstream, `127.0.0.1:${bothTtydPort}`)
  assert.equal(parsed.upstreams.orca.upstream, `127.0.0.1:${bothOrcaPort}`)
  // 心跳文件不存在 → 两个都 false
  assert.equal(parsed.upstreams.ttyd.alive, false)
  assert.equal(parsed.upstreams.orca.alive, false)
})

test('both：`/` 走 ttyd（并补 ttyd Basic），`/orca*` 走 orcad（剥前缀、清 Authorization）', async () => {
  // 根路径经 ttyd：网关注入 ttyd Basic（密码来自密文）。
  const root = await request(bothGatewayPort, '/', { Cookie: `orca_gw=${TOKEN}` })
  assert.equal(root.status, 200)
  assert.match(root.body, /^TTYD \/ /)

  // 网页终端静态资源也走 ttyd。
  const asset = await request(bothGatewayPort, '/token', { Cookie: `orca_gw=${TOKEN}` })
  assert.match(asset.body, /^TTYD \/token /)

  // `/orca` 前缀走 orcad，并把前缀剥掉：/orca → /，/orca/foo → /foo。
  const orcaRoot = await request(bothGatewayPort, '/orca', { Cookie: `orca_gw=${TOKEN}` })
  assert.match(orcaRoot.body, /^ORCA \/ /)
  const orcaSub = await request(bothGatewayPort, '/orca/api/x', { Authorization: 'Bearer platform-injected', Cookie: `orca_gw=${TOKEN}` })
  assert.match(orcaSub.body, /^ORCA \/api\/x /)
  // orcad 不该收到边缘注入的 Bearer（会污染它的鉴权），Authorization 被清空。
  assert.match(orcaSub.body, /auth=$/)
})

test('both：无令牌时 `/` 透传 ttyd 登录页，ttyd 路径 401，orcad 路径放行', async () => {
  const root = await request(bothGatewayPort, '/')
  assert.equal(root.status, 200) // 透传 ttyd 登录页
  // orcad 路径（/orca*）由 orcad 自己鉴权，网关不再返回 401（配对连不上的根因）。
  assert.equal((await request(bothGatewayPort, '/orca')).status, 200)
  // ttyd 路径仍要网关令牌。
  assert.equal((await request(bothGatewayPort, '/foo')).status, 401)
})

test('both：`/?token=` 直出终端页 + 种 Cookie；WebSocket 按路径分流到两个上游', async () => {
  const entry = await request(bothGatewayPort, `/?token=${TOKEN}`)
  assert.equal(entry.status, 200)
  assert.match(entry.body, /^TTYD \//)
  assert.match(String(entry.headers['set-cookie'] ?? ''), /orca_gw=/)

  // `/ws` → ttyd
  const ttydWs = await wsHandshakeBody(bothGatewayPort, '/ws', { Cookie: `orca_gw=${TOKEN}` })
  assert.match(ttydWs.status, /101/)
  assert.match(ttydWs.body, /TTYD-WS/)

  // `/ws?token=`（ttyd 前端拼的 URL）→ ttyd，令牌续传给上游
  const ttydWsQuery = await wsHandshakeBody(bothGatewayPort, `/ws?token=${TOKEN}`, {})
  assert.match(ttydWsQuery.status, /101/)
  assert.match(ttydWsQuery.body, /TTYD-WS \/ws\?token=/)

  // `/orca` 的 WebSocket → orcad（剥前缀成 /），**无令牌也放行**（orcad 自己做配对鉴权）
  const orcaWs = await wsHandshakeBody(bothGatewayPort, '/orca', { Cookie: `orca_gw=${TOKEN}` })
  assert.match(orcaWs.status, /101/)
  assert.match(orcaWs.body, /ORCA-WS/)

  const orcaWsNoToken = await wsHandshakeBody(bothGatewayPort, '/orca', {})
  assert.match(orcaWsNoToken.status, /101/)
  assert.match(orcaWsNoToken.body, /ORCA-WS/)

  // ttyd 的 `/ws` 无令牌仍拒绝（令牌门还在）
  const denied = await wsHandshake(bothGatewayPort, '/ws', {}).catch((error: Error) => error.message)
  assert.match(String(await denied), /no response|401/)
})

test('both：orcad 路径（/orca*）不过网关令牌门，ttyd 路径无令牌仍 401', async () => {
  // Orca 原生客户端配对时连 `wss://<域>/orca`，不带浏览器 Cookie——HTTP 面同理。
  const orcaRoot = await request(bothGatewayPort, '/orca', { Authorization: 'Bearer platform-injected' })
  assert.equal(orcaRoot.status, 200)
  assert.match(orcaRoot.body, /^ORCA \/ /)
  const orcaSub = await request(bothGatewayPort, '/orca/api/x')
  assert.equal(orcaSub.status, 200)
  assert.match(orcaSub.body, /^ORCA \/api\/x /)

  // ttyd 路径：无令牌依然 401（fail-closed）。
  assert.equal((await request(bothGatewayPort, '/token')).status, 401)
  assert.equal((await request(bothGatewayPort, '/ws')).status, 401)
})

test('单模板 orca：根路径与 WS 不过网关令牌门（orcad 自己鉴权）', async () => {
  const root = await request(gatewayPort, '/')
  assert.equal(root.status, 200)
  assert.equal(root.body, 'UPSTREAM-OK')
  const ws = await wsHandshake(gatewayPort, '/ws', {})
  assert.match(ws, /101/)
})

test('单模板 ttyd：根路径无令牌仍是 ttyd 登录页透传，子资源无令牌 401', async () => {
  const root = await request(ttydGatewayPort, '/')
  assert.equal(root.status, 200)
  const asset = await request(ttydGatewayPort, '/token')
  assert.equal(asset.status, 401)
})

test('gateway: cleanup', async () => {
  cleanup()
  assert.equal(true, true)
})
