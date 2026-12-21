// 业务流单测（全离线）：假 npc（假 spawn / 假私有文件）、假 orca pair CLI、假端口探测，
// 覆盖：vkey 保密（不进 storage/日志/argv）、ini 安全、多隧道、启停、重启、错误转换、
// 配对地址一致、操作必须主动触发（未点不启动/不生成）。
import { assert, test } from 'orca/testing'
import { buildNpcConfig } from './config'
import type { NpcChildHandle, NpcDeps, NpcPrivateFile, NpcSpawnSpec } from './npc'
import type { PairRunResult, PairRunner } from './pair'
import {
  NpsService,
  ORCA_TUNNEL_ID,
  STORAGE_SHORTCUTS,
  STORAGE_TUNNELS,
  VKEY_SECRET,
  revokeHint,
  type NpsDeps
} from './service'
import type { ProcessInfo } from './legacy'
import type { SettingsView, ShortcutRecord, TunnelRecord } from './protocol'

const VKEY = 'SUPERSECRET-VKEY-12345'

interface FakeNpc {
  spawns: Array<{ spec: NpcSpawnSpec; handle: FakeChild }>
  files: NpcPrivateFile[]
  removed: string[]
  /** onRuntime 回调记录（启动写 pid+confDir，停止/异常退出写 null）。 */
  runtime: Array<{ pid: number | null; confDir: string | null }>
  deps: NpcDeps
  /** 手动触发子进程输出（模拟 npc 日志）。 */
  emit(chunk: string): void
  /** 触发子进程退出。 */
  exit(code: number | null, signal?: string | null): void
}

interface FakeChild extends NpcChildHandle {
  killed: string[]
  pid: number
}

function fakeNpc(): FakeNpc {
  const spawns: Array<{ spec: NpcSpawnSpec; handle: FakeChild }> = []
  const files: NpcPrivateFile[] = []
  const removed: string[] = []
  const runtime: Array<{ pid: number | null; confDir: string | null }> = []
  const stdoutHandlers: Array<(chunk: string) => void> = []
  const exitHandlers: Array<(code: number | null, signal: string | null) => void> = []
  const errorHandlers: Array<(error: Error) => void> = []
  let nextPid = 4000
  let counter = 0

  const deps: NpcDeps = {
    spawn(spec) {
      const pid = nextPid++
      let exited = false
      const handle: FakeChild = {
        pid,
        killed: [],
        onStdout: (h) => stdoutHandlers.push(h),
        onStderr: () => {
          // 假实现只从 stdout 模拟日志，避免与 onStdout 重复计数
        },
        onExit: (h) => exitHandlers.push(h),
        onError: (h) => errorHandlers.push(h),
        kill: (signal) => {
          handle.killed.push(signal)
          // 真实进程收到 SIGTERM 会退出；假实现同步模拟，避免触发 SIGKILL 超时路径。
          if (signal === 'SIGTERM' && !exited) {
            exited = true
            for (const handler of exitHandlers) handler(0, null)
          }
        },
        isExited: () => exited
      }
      spawns.push({ spec, handle })
      return handle
    },
    async writePrivateConfig(content) {
      counter += 1
      const dir = `/private/fake-nps-${counter}`
      const file = { dir, path: `${dir}/npc.conf` }
      files.push(file)
      // 记录内容供测试检查（真实实现写 0600 文件）
      ;(file as NpcPrivateFile & { content?: string }).content = content
      return file
    },
    async removePrivateConfig(dir) {
      removed.push(dir)
    },
    killTimeoutMs: 20,
    now: () => 1_700_000_000_000,
    onRuntime: (record) => {
      runtime.push(record)
    }
  }

  return {
    spawns,
    files,
    removed,
    runtime,
    deps,
    emit(chunk) {
      for (const handler of stdoutHandlers) handler(chunk)
    },
    exit(code, signal = null) {
      for (const handler of exitHandlers) handler(code, signal)
    }
  }
}

interface Harness {
  service: NpsService
  npc: FakeNpc
  storage: Map<string, unknown>
  secrets: Map<string, string>
  settings: SettingsView
  settingsRef: { current: SettingsView }
  reachable: Set<number>
  pairCalls: string[][]
  pairResult: PairRunResult
  logs: string[]
  changedCount: { value: number }
  /** 假 DSH config.json 内容（按路径）；未登记路径模拟 ENOENT。 */
  legacyFiles: Map<string, string>
  /** 假系统进程列表。 */
  processes: ProcessInfo[]
  /** 记录发过信号的 pid。 */
  signals: Array<{ pid: number; signal: string }>
  /** 假进程存活表。 */
  alive: Set<number>
}

function harness(overrides: Partial<NpsDeps> = {}): Harness {
  const npc = fakeNpc()
  const storage = new Map<string, unknown>()
  const secrets = new Map<string, string>()
  const settingsRef = {
    current: {
      npsDomain: 'demo.example.com',
      bridgePort: 8024,
      npcPath: '/fake/bin/npc',
      orcaLocalPort: 6768,
      orcaBinary: '',
      legacyConfigPath: '/fake/dsh/config.json'
    } as SettingsView
  }
  const reachable = new Set<number>([6768])
  const pairCalls: string[][] = []
  const pairResult: PairRunResult = { code: 0, stdout: '', stderr: '' }
  const logs: string[] = []
  const changedCount = { value: 0 }
  const legacyFiles = new Map<string, string>()
  const processes: ProcessInfo[] = []
  const signals: Array<{ pid: number; signal: string }> = []
  const alive = new Set<number>()

  const deps: NpsDeps = {
    getSettings: async () => settingsRef.current,
    getVkey: async () => secrets.get(VKEY_SECRET) ?? '',
    setVkey: async (vkey) => {
      secrets.set(VKEY_SECRET, vkey)
    },
    deleteVkey: async () => {
      secrets.delete(VKEY_SECRET)
    },
    readTunnels: async () => (Array.isArray(storage.get(STORAGE_TUNNELS)) ? (storage.get(STORAGE_TUNNELS) as TunnelRecord[]) : []),
    writeTunnels: async (tunnels) => {
      storage.set(STORAGE_TUNNELS, tunnels)
    },
    readShortcuts: async () =>
      Array.isArray(storage.get(STORAGE_SHORTCUTS)) ? (storage.get(STORAGE_SHORTCUTS) as ShortcutRecord[]) : [],
    writeShortcuts: async (shortcuts) => {
      storage.set(STORAGE_SHORTCUTS, shortcuts)
    },
    probePort: async (_host, port) => reachable.has(port),
    fileExists: async () => true,
    npcDeps: npc.deps,
    runPair: async (args) => {
      pairCalls.push(args)
      return pairResult
    },
    readLegacyConfig: async (path) => {
      const content = legacyFiles.get(path)
      if (content === undefined) {
        const error = new Error(`ENOENT: no such file or directory, open '${path}'`) as NodeJS.ErrnoException
        error.code = 'ENOENT'
        throw error
      }
      return content
    },
    listProcesses: async () => processes.map((proc) => ({ ...proc })),
    signalProcess: (pid, signal) => {
      signals.push({ pid, signal: String(signal) })
      alive.delete(pid)
    },
    isProcessAlive: (pid) => alive.has(pid),
    sleep: async () => {},
    selfPid: () => 1,
    legacyKillTimeoutMs: 0,
    now: () => 1_700_000_000_000,
    randomId: () => 'abcd',
    log: (message) => logs.push(message),
    onChange: () => {
      changedCount.value += 1
    },
    ...overrides
  }
  const service = new NpsService(deps)
  return {
    service,
    npc,
    storage,
    secrets,
    settings: settingsRef.current,
    settingsRef,
    reachable,
    pairCalls,
    pairResult,
    logs,
    changedCount,
    legacyFiles,
    processes,
    signals,
    alive
  }
}

async function addTunnel(h: Harness, input: Partial<{ id: string; name: string; localPort: number; serverPort: number }> = {}): Promise<void> {
  const result = await h.service.saveTunnel({
    id: input.id,
    name: input.name ?? '测试隧道',
    localHost: '127.0.0.1',
    localPort: input.localPort ?? 6768,
    serverPort: input.serverPort ?? 17678
  })
  assert.equal(result.ok, true, result.message)
}

// ── vkey 保密 ────────────────────────────────────────────────────────────────
test('vkey 只进 secrets，不进 storage/快照/日志/argv；快照只给 hasVkey', async () => {
  const h = harness()
  assert.equal((await h.service.saveVkey(VKEY)).ok, true)
  assert.equal(h.secrets.get(VKEY_SECRET), VKEY)
  // storage 里没有任何 vkey
  assert.equal(JSON.stringify([...h.storage.entries()]).includes(VKEY), false)
  const snap = await h.service.snapshot({ probe: true })
  assert.equal(snap.hasVkey, true)
  assert.equal(JSON.stringify(snap).includes(VKEY), false)
  assert.equal(snap.tunnels.length, 0)
})

test('vkey 非法字符被拒（防 ini 注入）', async () => {
  const h = harness()
  for (const bad of ['', 'a b', 'a\nb', 'a]b', 'a=b']) {
    const result = await h.service.saveVkey(bad)
    assert.equal(result.ok, false, `should reject ${JSON.stringify(bad)}`)
  }
  assert.equal(h.secrets.has(VKEY_SECRET), false)
})

test('清除 vkey 后 hasVkey=false', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  const cleared = await h.service.clearVkey()
  assert.equal(cleared.hasVkey, false)
  assert.equal((await h.service.snapshot()).hasVkey, false)
})

// ── 隧道 CRUD + 冲突拦截 ─────────────────────────────────────────────────────
test('隧道 CRUD：新增、改、删、serverPort 冲突拦截', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  await addTunnel(h, { name: 'A', localPort: 6768, serverPort: 17678 })
  const conflict = await h.service.saveTunnel({ name: 'B', localHost: '127.0.0.1', localPort: 3444, serverPort: 17678 })
  assert.equal(conflict.ok, false)
  assert.match(conflict.message, /占用/)
  await addTunnel(h, { name: 'B', localPort: 3444, serverPort: 18001 })
  let snap = await h.service.snapshot({ probe: true })
  assert.equal(snap.tunnels.length, 2)
  assert.equal(snap.tunnels[0].remoteAddress, 'demo.example.com:17678')
  assert.equal(snap.tunnels[0].localReachable, true)

  const first = snap.tunnels[0]
  const updated = await h.service.saveTunnel({ id: first.id, name: 'A2', localHost: '127.0.0.1', localPort: 6768, serverPort: 17679 })
  assert.equal(updated.ok, true)
  snap = await h.service.snapshot()
  assert.equal(snap.tunnels.find((t) => t.id === first.id)?.name, 'A2')

  const deleted = await h.service.deleteTunnel({ id: first.id })
  assert.equal(deleted.ok, true)
  snap = await h.service.snapshot()
  assert.equal(snap.tunnels.length, 1)
})

test('端口校验：本地/公网端口非法被拒', async () => {
  const h = harness()
  assert.equal((await h.service.saveTunnel({ name: 'x', localPort: 0, serverPort: 17678 })).ok, false)
  assert.equal((await h.service.saveTunnel({ name: 'x', localPort: 6768, serverPort: 70000 })).ok, false)
  assert.equal((await h.service.saveTunnel({ name: '', localPort: 6768, serverPort: 17678 })).ok, false)
})

// ── 启动 / 状态 / 日志 / 错误转换 / 停止 ─────────────────────────────────────
test('启动 npc：单进程多隧道，vkey 不在 argv，配置写私有文件，日志上线/重连/错误转换', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  await addTunnel(h, { name: 'A', localPort: 6768, serverPort: 17678 })
  await addTunnel(h, { name: 'B', localPort: 3444, serverPort: 18001 })

  const started = await h.service.startNpc()
  assert.equal(started.ok, true, started.message)
  assert.equal(h.npc.spawns.length, 1, '单进程：只 spawn 一次')
  const spec = h.npc.spawns[0].spec
  assert.equal(spec.binary, '/fake/bin/npc')
  // vkey 不在 argv
  assert.equal(spec.args.join(' ').includes(VKEY), false)
  assert.ok(spec.args.some((arg) => arg.startsWith('-config=')))
  // 配置文件内容：单 common + 两条隧道，含 vkey
  const file = h.npc.files[0] as NpcPrivateFile & { content?: string }
  assert.match(file.content ?? '', /\[common\]/)
  assert.match(file.content ?? '', new RegExp(`vkey=${VKEY}`))
  assert.match(file.content ?? '', /server_port=17678/)
  assert.match(file.content ?? '', /server_port=18001/)

  let snap = await h.service.snapshot()
  assert.equal(snap.npc.state, 'starting')
  assert.deepEqual(snap.npc.activeTunnelIds.sort(), (await h.storage.get(STORAGE_TUNNELS) as TunnelRecord[]).map((t) => t.id).sort())

  // 模拟 npc 上线日志
  h.npc.emit('2026/01/01 [I] Successful connection with server\n')
  snap = await h.service.snapshot()
  assert.equal(snap.npc.state, 'online')
  assert.equal(snap.npc.retries, 0)

  // 重连日志 → reconnecting + 中文错误
  h.npc.emit('2026/01/01 [E] dial tcp: connect: connection refused\n')
  h.npc.emit('2026/01/01 [I] Reconnecting...\n')
  snap = await h.service.snapshot()
  assert.equal(snap.npc.state, 'reconnecting')
  assert.equal(snap.npc.retries, 1)
  assert.match(snap.npc.lastError, /连接被拒绝|bridge/)

  // 日志里没有 vkey（即使 npc 把配置打印出来）
  h.npc.emit(`2026/01/01 [I] vkey=${VKEY} something\n`)
  snap = await h.service.snapshot()
  assert.equal(snap.npc.logs.join('\n').includes(VKEY), false, 'vkey must be redacted in logs')
  assert.equal(JSON.stringify(snap).includes(VKEY), false)

  // 优雅停止：SIGTERM + 删除配置文件
  const stopped = await h.service.stopNpc()
  assert.equal(stopped.ok, true)
  assert.deepEqual(h.npc.spawns[0].handle.killed, ['SIGTERM'])
  assert.equal(h.npc.removed.length >= 1, true)
  snap = await h.service.snapshot()
  assert.equal(snap.npc.state, 'stopped')
  assert.deepEqual(snap.npc.activeTunnelIds, [])
})

test('vkey 缺失 / 没有启用隧道 / npc 不存在时启动给出人话错误', async () => {
  const h = harness()
  assert.equal((await h.service.startNpc()).ok, false)
  await h.service.saveVkey(VKEY)
  assert.equal((await h.service.startNpc()).ok, false) // 没有隧道
  await addTunnel(h, { name: 'A' })
  const noBin = harness({ fileExists: async () => false })
  await noBin.service.saveVkey(VKEY)
  await addTunnel(noBin, { name: 'A' })
  const result = await noBin.service.startNpc()
  assert.equal(result.ok, false)
  assert.match(result.message, /找不到 npc/)
})

test('npc 进程异常退出 → reconnecting 并保留原因', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  await addTunnel(h, { name: 'A' })
  await h.service.startNpc()
  h.npc.exit(1, null)
  const snap = await h.service.snapshot()
  assert.equal(snap.npc.state, 'reconnecting')
  assert.match(snap.npc.lastError, /npc 进程退出/)
})

test('隧道变更时若 npc 在跑会自动重启以应用新配置（仅本插件 npc）', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  await addTunnel(h, { name: 'A', localPort: 6768, serverPort: 17678 })
  await h.service.startNpc()
  assert.equal(h.npc.spawns.length, 1)
  await addTunnel(h, { name: 'B', localPort: 3444, serverPort: 18001 })
  assert.equal(h.npc.spawns.length, 2, '配置变化重启 npc')
  assert.equal(h.npc.spawns[0].handle.killed.includes('SIGTERM'), true)
  const file = h.npc.files[1] as NpcPrivateFile & { content?: string }
  assert.match(file.content ?? '', /server_port=18001/)
})

test('停用隧道后不再写进配置', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  await addTunnel(h, { name: 'A', serverPort: 17678 })
  await addTunnel(h, { name: 'B', serverPort: 18001 })
  const tunnels = h.storage.get(STORAGE_TUNNELS) as TunnelRecord[]
  const toggle = await h.service.toggleTunnel({ id: tunnels[1].id, enabled: false })
  assert.equal(toggle.ok, true)
  await h.service.startNpc()
  const file = h.npc.files[h.npc.files.length - 1] as NpcPrivateFile & { content?: string }
  assert.equal((file.content ?? '').includes('18001'), false)
  assert.match(file.content ?? '', /17678/)
})

// ── 一键暴露本机 Orca ────────────────────────────────────────────────────────
test('一键暴露本机 Orca：创建 orca-self 隧道、启动 npc、确认上线，并探测本地 6768', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  const promise = h.service.exposeOrca({ serverPort: 17678 })
  // fake npc 上线日志在启动后异步到达；这里等它 emit 一次。
  await new Promise((resolve) => setTimeout(resolve, 10))
  h.npc.emit('Successful connection with server\n')
  const result = await promise
  assert.equal(result.ok, true, result.message)
  assert.equal(result.remoteAddress, 'demo.example.com:17678')
  assert.equal(result.npcOnline, true)
  assert.equal(result.localReachable, true)
  const tunnels = h.storage.get(STORAGE_TUNNELS) as TunnelRecord[]
  const orca = tunnels.find((t) => t.id === ORCA_TUNNEL_ID)
  assert.ok(orca, 'orca-self tunnel created')
  assert.equal(orca?.localPort, 6768)
  assert.equal(orca?.serverPort, 17678)
  // 配置文件目标指向 127.0.0.1:6768
  const file = h.npc.files[0] as NpcPrivateFile & { content?: string }
  assert.match(file.content ?? '', /target_addr=127\.0\.0\.1:6768/)
  assert.match(file.content ?? '', /server_port=17678/)
})

test('一键暴露：公网端口与其它隧道冲突被拦截', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  await addTunnel(h, { name: '其它', serverPort: 17678 })
  const result = await h.service.exposeOrca({ serverPort: 17678 })
  assert.equal(result.ok, false)
  assert.match(result.message, /占用/)
})

test('一键暴露：本地 6768 不可达时如实警告但允许启动', async () => {
  const h = harness()
  h.reachable.delete(6768)
  await h.service.saveVkey(VKEY)
  const promise = h.service.exposeOrca({ serverPort: 17678 })
  await new Promise((resolve) => setTimeout(resolve, 10))
  h.npc.emit('Successful connection with server\n')
  const result = await promise
  assert.equal(result.ok, true)
  assert.equal(result.localReachable, false)
  assert.match(result.message, /不可达/)
})

// ── 生成配对链接（必须主动触发；地址一致；不落盘） ──────────────────────────
test('未暴露 / npc 未上线时不调用 orca pair（不会自动生成）', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  const noTunnel = await h.service.generatePairing()
  assert.equal(noTunnel.ok, false)
  assert.equal(h.pairCalls.length, 0, 'must not run orca pair without an explicit orca tunnel')

  await addTunnel(h, { id: ORCA_TUNNEL_ID, name: '本机 Orca', localPort: 6768, serverPort: 17678 })
  const notOnline = await h.service.generatePairing()
  assert.equal(notOnline.ok, false)
  assert.equal(h.pairCalls.length, 0, 'must not run orca pair before npc is online')
})

test('生成配对前置检查：本机 Orca 端口不可达时拒绝且不调用 orca pair', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  const promise = h.service.exposeOrca({ serverPort: 17678 })
  await new Promise((resolve) => setTimeout(resolve, 10))
  h.npc.emit('Successful connection with server\n')
  await promise
  h.reachable.delete(6768)
  const unreachable = await h.service.generatePairing()
  assert.equal(unreachable.ok, false)
  assert.match(unreachable.message, /不可达/)
  assert.equal(unreachable.pairingUrl, '')
  assert.equal(h.pairCalls.length, 0, 'must not run orca pair when local Orca is unreachable')
})

test('生成配对链接：--address 与 serverPort 完全一致，返回链接且不写 storage/日志', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  const promise = h.service.exposeOrca({ serverPort: 17678 })
  await new Promise((resolve) => setTimeout(resolve, 10))
  h.npc.emit('Successful connection with server\n')
  await promise

  h.pairResult.code = 0
  h.pairResult.stdout = JSON.stringify({
    pairingUrl: 'orca://pair?endpoint=ws://demo.example.com:17678&deviceId=dev1',
    endpoint: 'ws://demo.example.com:17678',
    webClientUrl: 'http://demo.example.com:17678/web-index.html#pairing=orca%3A%2F%2Fpair%3Fendpoint%3Dws%3A%2F%2Fdemo.example.com%3A17678'
  })
  const before = JSON.stringify([...h.storage.entries()])
  const pairing = await h.service.generatePairing()
  assert.equal(pairing.ok, true, pairing.message)
  assert.deepEqual(h.pairCalls, [['--address', 'demo.example.com:17678', '--json']])
  assert.equal(pairing.address, 'demo.example.com:17678')
  assert.match(pairing.pairingUrl, /^orca:\/\/pair\?/)
  assert.match(pairing.webClientUrl, /web-index\.html#pairing=/)
  assert.equal(pairing.endpoint, 'ws://demo.example.com:17678')
  // 配对链接不落 storage
  assert.equal(JSON.stringify([...h.storage.entries()]), before)
  assert.equal(JSON.stringify([...h.storage.entries()]).includes('orca://pair'), false)
  // 不写日志
  assert.equal(h.logs.join('\n').includes('orca://pair'), false)
  // 提醒关闭隧道≠撤销设备
  assert.equal(pairing.revokeHint, revokeHint())
  assert.match(pairing.revokeHint, /orca pair devices/)
  assert.match(pairing.revokeHint, /orca pair revoke/)
})

test('生成配对：orca pair 失败或解析不出时如实报错，不伪造链接', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  const promise = h.service.exposeOrca({ serverPort: 17678 })
  await new Promise((resolve) => setTimeout(resolve, 10))
  h.npc.emit('Successful connection with server\n')
  await promise

  h.pairResult.code = 1
  h.pairResult.stdout = 'SECRET-STDOUT-CREDENTIAL'
  h.pairResult.stderr = 'SECRET-STDERR-CREDENTIAL'
  const failed = await h.service.generatePairing()
  assert.equal(failed.ok, false)
  assert.match(failed.message, /退出码 1/)
  assert.equal(failed.message.includes('SECRET-STDERR-CREDENTIAL'), false, 'must not leak CLI stderr')
  assert.equal(failed.message.includes('SECRET-STDOUT-CREDENTIAL'), false, 'must not leak CLI stdout')
  assert.equal(failed.pairingUrl, '')

  h.pairResult.code = 0
  h.pairResult.stdout = 'nothing useful'
  h.pairResult.stderr = ''
  const unparsed = await h.service.generatePairing()
  assert.equal(unparsed.ok, false)
  assert.equal(unparsed.pairingUrl, '')
})

test('配对 fail-closed：endpoint 端口/主机不一致或 webClientUrl 缺失/错位时拒绝返回链接', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  const promise = h.service.exposeOrca({ serverPort: 17678 })
  await new Promise((resolve) => setTimeout(resolve, 10))
  h.npc.emit('Successful connection with server\n')
  await promise
  const goodWeb = 'http://demo.example.com:17678/web-index.html#pairing=orca%3A%2F%2Fpair%3Fcode%3Dabc'

  // 端口不一致
  h.pairResult.code = 0
  h.pairResult.stdout = JSON.stringify({
    pairingUrl: 'orca://pair?endpoint=ws://demo.example.com:19999',
    endpoint: 'ws://demo.example.com:19999',
    webClientUrl: 'http://demo.example.com:19999/web-index.html#pairing=orca%3A%2F%2Fpair%3Fcode%3Dabc'
  })
  const wrongPort = await h.service.generatePairing()
  assert.equal(wrongPort.ok, false)
  assert.match(wrongPort.message, /端口/)
  assert.equal(wrongPort.pairingUrl, '')
  assert.equal(wrongPort.webClientUrl, '')

  // 主机不一致
  h.pairResult.stdout = JSON.stringify({
    pairingUrl: 'orca://pair?endpoint=ws://other.example.com:17678',
    endpoint: 'ws://other.example.com:17678',
    webClientUrl: 'http://other.example.com:17678/web-index.html#pairing=orca%3A%2F%2Fpair%3Fcode%3Dabc'
  })
  const wrongHost = await h.service.generatePairing()
  assert.equal(wrongHost.ok, false)
  assert.match(wrongHost.message, /主机/)
  assert.equal(wrongHost.pairingUrl, '')

  // endpoint 一致但缺少 webClientUrl（不自行拼造）
  h.pairResult.stdout = JSON.stringify({
    pairingUrl: 'orca://pair?endpoint=ws://demo.example.com:17678',
    endpoint: 'ws://demo.example.com:17678'
  })
  const missingWeb = await h.service.generatePairing()
  assert.equal(missingWeb.ok, false)
  assert.match(missingWeb.message, /网页链接/)
  assert.equal(missingWeb.pairingUrl, '')

  // webClientUrl 指向错误 host
  h.pairResult.stdout = JSON.stringify({
    pairingUrl: 'orca://pair?endpoint=ws://demo.example.com:17678',
    endpoint: 'ws://demo.example.com:17678',
    webClientUrl: 'http://evil.example.com:17678/web-index.html#pairing=orca%3A%2F%2Fpair%3Fcode%3Dabc'
  })
  const badWeb = await h.service.generatePairing()
  assert.equal(badWeb.ok, false)
  assert.match(badWeb.message, /网页链接/)
  assert.equal(badWeb.pairingUrl, '')

  // 全都一致才返回
  h.pairResult.stdout = JSON.stringify({
    pairingUrl: 'orca://pair?endpoint=ws://demo.example.com:17678&code=abc',
    endpoint: 'ws://demo.example.com:17678',
    webClientUrl: goodWeb
  })
  const okResult = await h.service.generatePairing()
  assert.equal(okResult.ok, true, okResult.message)
  assert.equal(okResult.webClientUrl, goodWeb)
})

test('手机/网页连接预览：复用 runtime 配对、scope 明确、不泄露到 storage/日志', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  // 未暴露时也明确失败且说明 runtime scope
  const noTunnel = await h.service.orcaConnectPreview()
  assert.equal(noTunnel.ok, false)
  assert.equal(noTunnel.scope, 'runtime')
  assert.match(noTunnel.appHint, /Web 客户端/)
  assert.match(noTunnel.appHint, /Mobile/)
  const promise = h.service.exposeOrca({ serverPort: 17678 })
  await new Promise((resolve) => setTimeout(resolve, 10))
  h.npc.emit('Successful connection with server\n')
  await promise
  h.pairResult.code = 0
  h.pairResult.stdout = JSON.stringify({
    pairingUrl: 'orca://pair?code=abc',
    endpoint: 'ws://demo.example.com:17678',
    webClientUrl: 'http://demo.example.com:17678/web-index.html#pairing=orca%3A%2F%2Fpair%3Fcode%3Dabc'
  })
  const preview = await h.service.orcaConnectPreview()
  assert.equal(preview.ok, true, preview.message)
  assert.equal(preview.scope, 'runtime')
  assert.match(preview.webClientUrl, /web-index\.html#pairing=/)
  assert.equal(JSON.stringify([...h.storage.entries()]).includes('orca://pair'), false)
  assert.equal(h.logs.join('\n').includes('orca://pair'), false)
})

test('查看已配对设备：只读解析、失败不泄 CLI 输出', async () => {
  const h = harness()
  h.pairResult.code = 0
  h.pairResult.stdout = JSON.stringify({
    ok: true,
    result: { devices: [{ deviceId: 'dev-1', name: 'Runtime 1', scope: 'runtime', pairedAt: 100, lastSeenAt: 200 }] }
  })
  const devices = await h.service.orcaDevices()
  assert.equal(devices.ok, true, devices.message)
  assert.equal(devices.devices.length, 1)
  assert.equal(devices.devices[0].deviceId, 'dev-1')
  assert.match(devices.revokeHint, /orca pair revoke/)
  assert.deepEqual(h.pairCalls, [['devices', '--json']])
  assert.equal(JSON.stringify([...h.storage.entries()]).includes('dev-1'), false)

  h.pairResult.code = 2
  h.pairResult.stderr = 'SECRET-DEVICE-OUTPUT'
  const failed = await h.service.orcaDevices()
  assert.equal(failed.ok, false)
  assert.equal(failed.message.includes('SECRET-DEVICE-OUTPUT'), false)
})

// ── 快捷入口 ─────────────────────────────────────────────────────────────────
test('快捷入口：保存普通 http(s)、快照只给 origin、按需取 URL、排序/启停/删除', async () => {
  const h = harness()
  const first = await h.service.saveShortcut({ title: 'DSH', url: 'https://dsh.example.com/panel', description: '旧控制台' })
  assert.equal(first.ok, true, first.message)
  const second = await h.service.saveShortcut({ title: '本机服务', url: 'http://127.0.0.1:3000/' })
  assert.equal(second.ok, true, second.message)

  let snap = await h.service.snapshot()
  assert.equal(snap.shortcuts.length, 2)
  assert.equal(snap.shortcuts[0].title, 'DSH')
  assert.equal(snap.shortcuts[0].origin, 'https://dsh.example.com')
  assert.equal(JSON.stringify(snap).includes('/panel'), false, 'full shortcut url must not enter snapshot')
  assert.deepEqual(snap.capabilities, { httpApiHost: false, dynamicQrImage: false, externalOpen: true })

  const stored = h.storage.get(STORAGE_SHORTCUTS) as ShortcutRecord[]
  assert.equal(stored.length, 2)
  const id = stored[0].id
  const full = await h.service.getShortcutUrl({ id })
  assert.equal(full.ok, true)
  assert.equal(full.url, 'https://dsh.example.com/panel')

  const moved = await h.service.moveShortcut({ id, direction: 'down' })
  assert.equal(moved.ok, true)
  snap = await h.service.snapshot()
  assert.equal(snap.shortcuts[0].title, '本机服务')
  assert.equal(snap.shortcuts[1].title, 'DSH')

  const toggled = await h.service.toggleShortcut({ id, enabled: false })
  assert.equal(toggled.ok, true)
  const blocked = await h.service.getShortcutUrl({ id })
  assert.equal(blocked.ok, false)
  assert.match(blocked.message, /停用/)
  // 编辑已停用入口时仍可取回 URL
  const forEdit = await h.service.getShortcutUrl({ id, forEdit: true })
  assert.equal(forEdit.ok, true)
  assert.equal(forEdit.url, 'https://dsh.example.com/panel')

  const deleted = await h.service.deleteShortcut({ id })
  assert.equal(deleted.ok, true)
  snap = await h.service.snapshot()
  assert.equal(snap.shortcuts.length, 1)
})

test('快捷入口拒绝凭据/危险 URL，错误不回显完整链接', async () => {
  const h = harness()
  const badUrls = [
    '',
    'javascript:alert(1)',
    'file:///etc/passwd',
    'https://user:pass@example.com/',
    'https://example.com/page#access_token=abc',
    'https://example.com/?token=SECRET123',
    'https://example.com/?x=1&api_key=SECRET123',
    'https://example.com/?pairing=orca%3A%2F%2Fpair%3Fcode%3Dabc',
    'orca://pair?code=abc',
    'https://example.com/?x=orca%3A%2F%2Fpair%3Fcode%3Dabc',
    'https://example.com/has space'
  ]
  for (const url of badUrls) {
    const result = await h.service.saveShortcut({ title: '坏链接', url })
    assert.equal(result.ok, false, `should reject ${url}`)
    assert.equal(result.message.includes('SECRET123'), false)
  }
  assert.equal(h.storage.has(STORAGE_SHORTCUTS), false)
  const emptyTitle = await h.service.saveShortcut({ title: '  ', url: 'https://example.com' })
  assert.equal(emptyTitle.ok, false)
  // 编辑不存在的 id 也失败
  const missing = await h.service.saveShortcut({ id: 'nope', title: 'x', url: 'https://example.com' })
  assert.equal(missing.ok, false)
})

// ── 诊断 ─────────────────────────────────────────────────────────────────────
test('health：本地端口可达性 / npc 二进制 / vkey 状态', async () => {
  const h = harness()
  const health0 = await h.service.health()
  assert.equal(health0.hasVkey, false)
  assert.equal(health0.npcBinaryExists, true)
  assert.equal(health0.localReachable, true)
  await h.service.saveVkey(VKEY)
  await addTunnel(h, { name: 'A' })
  await h.service.startNpc()
  h.npc.emit('Successful connection with server\n')
  const health1 = await h.service.health()
  assert.equal(health1.hasVkey, true)
  assert.equal(health1.npc.state, 'online')
})

test('shutdown 优雅关闭本插件 npc', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  await addTunnel(h, { name: 'A' })
  await h.service.startNpc()
  await h.service.shutdown()
  assert.equal(h.npc.spawns[0].handle.killed.includes('SIGTERM'), true)
  assert.equal(h.npc.removed.length >= 1, true)
})

test('运行时记录：启动写 pid+confDir，停止/异常退出清空（便于重启时清理孤儿）', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  await addTunnel(h, { name: 'A' })
  await h.service.startNpc()
  // 启动后至少有一条带 pid + confDir 的运行时记录
  const started = h.npc.runtime.filter((r) => r.pid !== null && r.confDir !== null)
  assert.equal(started.length >= 1, true, 'start must report pid + confDir')
  assert.equal(h.npc.runtime[h.npc.runtime.length - 1].pid, h.npc.spawns[0].handle.pid)
  // 停止后清空
  await h.service.stopNpc()
  const last = h.npc.runtime[h.npc.runtime.length - 1]
  assert.deepEqual(last, { pid: null, confDir: null })
})

test('npc 异常退出：清空运行时记录（不留下带 vkey 的 confDir 路径）', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  await addTunnel(h, { name: 'A' })
  await h.service.startNpc()
  h.npc.exit(1, null)
  const last = h.npc.runtime[h.npc.runtime.length - 1]
  assert.deepEqual(last, { pid: null, confDir: null })
})

test('生成配置文件的多隧道与 buildNpcConfig 口径一致', () => {
  const result = buildNpcConfig({
    domain: 'demo.example.com',
    bridgePort: 8024,
    vkey: VKEY,
    tunnels: [
      { id: 'a', localHost: '127.0.0.1', localPort: 6768, serverPort: 17678 },
      { id: 'b', localHost: '127.0.0.1', localPort: 3444, serverPort: 18001 }
    ]
  })
  assert.equal(result.ok, true)
  assert.equal((result.content.match(/server_port=/g) ?? []).length, 2)
})

// ── 从 DSH 配置一键导入（只在点击时；vkey 不回显/不落 storage/日志/返回） ────
function legacyConfigJson(overrides: Record<string, unknown> = {}): string {
  return JSON.stringify({
    port: 7711,
    npsServer: 'demo.example.com',
    bridgePort: 8024,
    vkey: VKEY,
    connType: 'tcp',
    npcMode: 'config',
    tunnels: [
      { id: 'dsh', name: 'DSH 网页', localPort: 7788, serverPort: 10086, autoStart: true },
      { id: 'panel', name: '控制面板', localPort: 7712, serverPort: 10087, autoStart: true }
    ],
    ...overrides
  })
}

test('导入 DSH 配置：vkey 写入 secrets，隧道默认停用，返回摘要不含 vkey', async () => {
  const h = harness()
  h.legacyFiles.set('/fake/dsh/config.json', legacyConfigJson())
  const result = await h.service.importLegacy()
  assert.equal(result.ok, true, result.message)
  assert.equal(result.vkeySaved, true)
  assert.equal(h.secrets.get(VKEY_SECRET), VKEY)
  assert.equal(result.imported, 2)
  assert.equal(result.skipped, 0)
  assert.deepEqual(result.importedTunnelIds.sort(), ['dsh', 'panel'])
  assert.equal(result.legacyNpsServer, 'demo.example.com')
  assert.equal(result.legacyBridgePort, 8024)
  assert.equal(result.domainMatches, true)
  assert.equal(result.bridgePortMatches, true)

  // 隧道以 enabled:false 写入 storage，不含 vkey
  const tunnels = h.storage.get(STORAGE_TUNNELS) as TunnelRecord[]
  assert.equal(tunnels.length, 2)
  assert.equal(tunnels.every((tunnel) => tunnel.enabled === false), true)
  assert.equal(tunnels.find((t) => t.id === 'dsh')?.localPort, 7788)
  assert.equal(tunnels.find((t) => t.id === 'dsh')?.serverPort, 10086)

  // vkey 绝不进 storage / 返回值 / 日志 / 快照 / 错误
  assert.equal(JSON.stringify([...h.storage.entries()]).includes(VKEY), false)
  assert.equal(JSON.stringify(result).includes(VKEY), false)
  assert.equal(h.logs.join('\n').includes(VKEY), false)
  const snap = await h.service.snapshot()
  assert.equal(snap.hasVkey, true)
  assert.equal(JSON.stringify(snap).includes(VKEY), false)
})

test('导入 DSH 配置：配置文件缺失 / 坏 JSON / 结构不对 / vkey 缺失都给出人话错误且不写入', async () => {
  const h = harness()
  // 缺失（未登记路径 → ENOENT）
  const missing = await h.service.importLegacy()
  assert.equal(missing.ok, false)
  assert.match(missing.message, /文件不存在/)
  assert.equal(missing.vkeySaved, false)
  assert.equal(h.secrets.has(VKEY_SECRET), false)

  // 坏 JSON（内容里带 vkey，错误信息不能带出）
  h.legacyFiles.set('/fake/dsh/config.json', `{"vkey": "${VKEY}", broken`)
  const badJson = await h.service.importLegacy()
  assert.equal(badJson.ok, false)
  assert.match(badJson.message, /不是合法 JSON/)
  assert.equal(badJson.message.includes(VKEY), false)
  assert.equal(JSON.stringify(badJson).includes(VKEY), false)

  // 顶层不是对象
  h.legacyFiles.set('/fake/dsh/config.json', '[]')
  assert.equal((await h.service.importLegacy()).ok, false)

  // vkey 缺失
  h.legacyFiles.set('/fake/dsh/config.json', legacyConfigJson({ vkey: '' }))
  const noVkey = await h.service.importLegacy()
  assert.equal(noVkey.ok, false)
  assert.match(noVkey.message, /缺少 vkey/)
  assert.equal(h.secrets.has(VKEY_SECRET), false)
  assert.equal(h.storage.has(STORAGE_TUNNELS), false)

  // vkey 非法（带注入字符）
  h.legacyFiles.set('/fake/dsh/config.json', legacyConfigJson({ vkey: 'bad;vkey' }))
  const badVkey = await h.service.importLegacy()
  assert.equal(badVkey.ok, false)
  assert.match(badVkey.message, /vkey 非法/)
  assert.equal(h.secrets.has(VKEY_SECRET), false)
})

test('导入 DSH 配置：重复导入幂等，跳过已存在 serverPort/id（含 orca-self 不覆盖）', async () => {
  const h = harness()
  // 已有 orca-self 隧道，公网端口 10086（与 DSH 的 dsh 隧道冲突）
  await addTunnel(h, { id: ORCA_TUNNEL_ID, name: '本机 Orca', localPort: 6768, serverPort: 10086 })
  h.legacyFiles.set(
    '/fake/dsh/config.json',
    JSON.stringify({
      npsServer: 'demo.example.com',
      bridgePort: 8024,
      vkey: VKEY,
      tunnels: [
        { id: ORCA_TUNNEL_ID, name: '伪造的 orca-self', localPort: 9999, serverPort: 20000 },
        { id: 'dsh', name: 'DSH 网页', localPort: 7788, serverPort: 10086 },
        { id: 'panel', name: '控制面板', localPort: 7712, serverPort: 10087 },
        { id: 'bad', name: '非法', localPort: 0, serverPort: 10088 }
      ]
    })
  )
  const first = await h.service.importLegacy()
  assert.equal(first.ok, true, first.message)
  assert.equal(first.imported, 1)
  assert.deepEqual(first.importedTunnelIds, ['panel'])
  assert.equal(first.skipped, 2)
  assert.deepEqual(first.skippedTunnelIds.sort(), ['dsh', 'orca-self'])
  assert.equal(first.skippedInvalid, 1)
  let tunnels = h.storage.get(STORAGE_TUNNELS) as TunnelRecord[]
  assert.equal(tunnels.length, 2)
  // orca-self 不被覆盖
  const orca = tunnels.find((t) => t.id === ORCA_TUNNEL_ID)
  assert.equal(orca?.name, '本机 Orca')
  assert.equal(orca?.localPort, 6768)
  assert.equal(orca?.serverPort, 10086)

  // 重复导入：幂等（不再新增，仍然跳过）
  const second = await h.service.importLegacy()
  assert.equal(second.ok, true)
  assert.equal(second.imported, 0)
  assert.equal(second.skipped, 3)
  tunnels = h.storage.get(STORAGE_TUNNELS) as TunnelRecord[]
  assert.equal(tunnels.length, 2)
  assert.equal(JSON.stringify([...h.storage.entries()]).includes(VKEY), false)
})

test('导入 DSH 配置：服务端地址/端口与当前设置不一致时提示核对', async () => {
  const h = harness()
  h.legacyFiles.set('/fake/dsh/config.json', legacyConfigJson({ npsServer: 'other.example.com', bridgePort: 9000 }))
  const result = await h.service.importLegacy()
  assert.equal(result.ok, true)
  assert.equal(result.domainMatches, false)
  assert.equal(result.bridgePortMatches, false)
  assert.match(result.message, /核对/)
  assert.equal(result.legacyNpsServer, 'other.example.com')
  assert.equal(result.legacyBridgePort, 9000)
  assert.equal(result.currentNpsDomain, 'demo.example.com')
  assert.equal(result.currentBridgePort, 8024)
})

test('导入 DSH 配置：legacyConfigPath 设置项可覆盖读取路径', async () => {
  const h = harness()
  h.settingsRef.current = { ...h.settingsRef.current, legacyConfigPath: '/custom/legacy.json' }
  h.legacyFiles.set('/custom/legacy.json', legacyConfigJson())
  const result = await h.service.importLegacy()
  assert.equal(result.ok, true, result.message)
  assert.equal(result.configPath, '/custom/legacy.json')
  assert.equal(result.imported, 2)
})

// ── 检测并停止 DSH 遗留 npc（注入进程列表与终止函数） ────────────────────────
test('快照检测 DSH 遗留 npc：只匹配 nps-manager/bin/npc 或 dsh-control-npc.conf，排除本插件进程', async () => {
  const h = harness()
  h.processes.push(
    { pid: 1, command: '/usr/bin/init' },
    { pid: 51789, command: '/Users/x/nps-manager/bin/npc -config=/var/folders/dsh-control-npc.conf -log=stdout -log_level=7' },
    { pid: 50000, command: '/tmp/orca-nps-abc123/npc -config=/tmp/orca-nps-abc123/npc.conf' },
    { pid: 50001, command: '/usr/bin/grep nps-manager/bin/npc' },
    { pid: 50002, command: '/opt/other/nps-manager/bin/npc -config=/tmp/dsh-control-npc.conf' }
  )
  const snap = await h.service.snapshot()
  assert.equal(snap.legacyNpc.present, true)
  assert.deepEqual(snap.legacyNpc.pids, [50002, 51789])
  assert.match(snap.legacyNpc.hint, /同一 vkey/)
  // 不包含本插件私有配置的 npc 与无关进程
  assert.equal(snap.legacyNpc.pids.includes(50000), false)
  assert.equal(snap.legacyNpc.pids.includes(1), false)
})

test('快照：没有遗留 npc 时 legacyNpc.present=false, pids 为空', async () => {
  const h = harness()
  h.processes.push({ pid: 1, command: '/usr/bin/init' })
  const snap = await h.service.snapshot()
  assert.deepEqual(snap.legacyNpc, { present: false, pids: [], hint: '' })
})

test('检测到 DSH 遗留 npc 时保守阻止启动本插件 npc（同一 vkey 只留一个 npc）', async () => {
  const h = harness()
  await h.service.saveVkey(VKEY)
  await addTunnel(h, { name: 'A' })
  h.processes.push({ pid: 51789, command: '/Users/x/nps-manager/bin/npc -config=/var/folders/dsh-control-npc.conf' })
  const started = await h.service.startNpc()
  assert.equal(started.ok, false)
  assert.match(started.message, /遗留 npc/)
  assert.match(started.message, /51789/)
  assert.equal(h.npc.spawns.length, 0, 'must not spawn a second npc while legacy npc runs')
  // 停止遗留后（模拟进程消失）可以正常启动
  h.processes.splice(0, h.processes.length)
  const startedAgain = await h.service.startNpc()
  assert.equal(startedAgain.ok, true, startedAgain.message)
  assert.equal(h.npc.spawns.length, 1)
})

test('停止遗留 npc：只对匹配到的 pid 发 SIGTERM，不碰无关进程与本插件自身', async () => {
  const h = harness()
  h.processes.push(
    { pid: 1, command: '/usr/bin/init' },
    { pid: 51789, command: '/Users/x/nps-manager/bin/npc -config=/var/folders/dsh-control-npc.conf -log=stdout -log_level=7' },
    { pid: 50000, command: '/tmp/orca-nps-abc/npc -config=/tmp/orca-nps-abc/npc.conf' }
  )
  h.alive.add(51789).add(1).add(50000)
  const result = await h.service.stopLegacyNpc()
  assert.equal(result.ok, true, result.message)
  assert.deepEqual(result.stopped, [51789])
  assert.deepEqual(result.remaining, [])
  assert.deepEqual(h.signals, [{ pid: 51789, signal: 'SIGTERM' }])
  // 无关进程与本插件 npc 仍存活
  assert.equal(h.alive.has(1), true)
  assert.equal(h.alive.has(50000), true)
  // 进程消失后快照不再报告遗留（模拟 ps 结果更新）
  h.processes.splice(h.processes.findIndex((proc) => proc.pid === 51789), 1)
  const snap = await h.service.snapshot()
  assert.equal(snap.legacyNpc.present, false)
  assert.deepEqual(snap.legacyNpc.pids, [])
})

test('停止遗留 npc：SIGTERM 后仍存活则升级 SIGKILL；无遗留时不动任何进程', async () => {
  const h = harness()
  // 让 SIGTERM 不生效：自定义 signalProcess 只在 SIGKILL 时移除存活
  const stubborn = new Set<number>([4242])
  const calls: Array<{ pid: number; signal: string }> = []
  const h2 = harness({
    listProcesses: async () => [{ pid: 4242, command: '/x/nps-manager/bin/npc -config=/tmp/x' }],
    signalProcess: (pid, signal) => {
      calls.push({ pid, signal: String(signal) })
      if (signal === 'SIGKILL') stubborn.delete(pid)
    },
    isProcessAlive: (pid) => stubborn.has(pid),
    sleep: async () => {}
  })
  const result = await h2.service.stopLegacyNpc()
  assert.equal(result.ok, true)
  assert.deepEqual(result.stopped, [4242])
  assert.deepEqual(result.remaining, [])
  assert.deepEqual(calls.map((c) => c.signal), ['SIGTERM', 'SIGKILL'])

  // 没有遗留进程时不发任何信号
  const empty = await h.service.stopLegacyNpc()
  assert.equal(empty.ok, true)
  assert.deepEqual(empty.stopped, [])
  assert.deepEqual(h.signals, [])
})
