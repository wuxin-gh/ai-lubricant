// 从旧 DSH nps-manager 的 config.json 导入（只读）+ 识别 DSH 遗留 npc 进程。
//
// 安全口径：
// * 只在主人明确点击「一键导入」后读取固定路径的 DSH config.json，绝不自动读取/导入 vkey；
// * 不修改 DSH 目录下的任何文件；
// * vkey 只通过解析结果交给 service 写入 orca.secrets，绝不出现在返回值、日志、错误信息里
//   （连 JSON.parse 的原始错误也不透传，避免把文件片段带出来）；
// * 遗留 npc 检测只根据命令行匹配 `nps-manager/bin/npc` 或 `dsh-control-npc.conf`，
//   并排除本插件自己的进程与私有配置目录（`orca-nps-`）。

export const DEFAULT_LEGACY_CONFIG_PATH =
  '/Users/wuxin/Documents/deepseek-harness/default-workspace/nps-manager/config.json'

export interface LegacyTunnel {
  id: string
  name: string
  localHost: string
  localPort: number
  serverPort: number
}

export interface ParsedLegacyConfig {
  ok: true
  /** 仅交给 service 写 secrets；不要放进任何返回/日志。 */
  vkey: string
  /** DSH 里配置的 npsServer（缺省为空串）。 */
  npsServer: string
  /** DSH 里配置的 bridgePort（缺省为 null）。 */
  bridgePort: number | null
  tunnels: LegacyTunnel[]
  /** DSH 配置里字段非法而被跳过的隧道条数。 */
  skippedInvalid: number
}

export interface LegacyParseError {
  ok: false
  message: string
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

/**
 * 解析并校验 DSH config.json 的文本。vkey 缺失/非法直接报错（不写入任何东西）。
 * 错误信息绝不包含 vkey 或原始文件内容。
 */
export function parseLegacyConfigText(
  text: string,
  validators: {
    validateVkey(raw: string): { ok: true; vkey: string } | { ok: false; message: string }
    normalizeDomain(raw: string): { ok: true; host: string } | { ok: false; message: string }
    parsePort(raw: unknown): number | null
  }
): ParsedLegacyConfig | LegacyParseError {
  if (typeof text !== 'string' || !text.trim()) {
    return { ok: false, message: 'DSH 配置文件是空的' }
  }
  if (text.length > 1024 * 1024) {
    return { ok: false, message: 'DSH 配置文件过大（超过 1MB），已拒绝读取' }
  }
  let parsed: unknown
  try {
    parsed = JSON.parse(text)
  } catch {
    // 故意不透传 JSON.parse 的原始错误（可能带文件内容片段）
    return { ok: false, message: 'DSH 配置文件不是合法 JSON，无法导入' }
  }
  if (!isRecord(parsed)) {
    return { ok: false, message: 'DSH 配置结构不对：顶层应为 JSON 对象' }
  }

  const rawVkey = parsed.vkey
  if (typeof rawVkey !== 'string' || !rawVkey.trim()) {
    return { ok: false, message: 'DSH 配置里缺少 vkey，无法导入' }
  }
  const vkeyCheck = validators.validateVkey(rawVkey)
  if (!vkeyCheck.ok) {
    // vkeyCheck.message 本身不含 vkey
    return { ok: false, message: `DSH 配置里的 vkey 非法：${vkeyCheck.message}` }
  }

  if (typeof parsed.npsServer !== 'string' || !parsed.npsServer.trim()) {
    return { ok: false, message: 'DSH 配置缺少 npsServer 或格式不正确' }
  }
  const domain = validators.normalizeDomain(parsed.npsServer)
  if (!domain.ok) return { ok: false, message: `DSH 配置里的 npsServer 非法：${domain.message}` }
  const npsServer = domain.host

  const bridgePort = validators.parsePort(parsed.bridgePort)
  if (bridgePort === null) return { ok: false, message: 'DSH 配置缺少合法的 bridgePort（需 1..65535）' }

  const tunnels: LegacyTunnel[] = []
  let skippedInvalid = 0
  const rawTunnels = parsed.tunnels
  if (!Array.isArray(rawTunnels)) {
    return { ok: false, message: 'DSH 配置缺少 tunnels 数组或格式不正确' }
  }
  for (const item of rawTunnels) {
    if (!isRecord(item)) {
      skippedInvalid += 1
      continue
    }
    const localPort = validators.parsePort(item.localPort)
    const serverPort = validators.parsePort(item.serverPort)
    if (localPort === null || serverPort === null) {
      skippedInvalid += 1
      continue
    }
    const rawHost = typeof item.localHost === 'string' ? item.localHost.trim() : ''
    const localHost = rawHost || '127.0.0.1'
    if (!validators.normalizeDomain(localHost).ok) {
      skippedInvalid += 1
      continue
    }
    const rawId = typeof item.id === 'string' ? item.id.trim() : ''
    const rawName = typeof item.name === 'string' ? item.name.trim() : ''
    const id = (rawId || `legacy-${serverPort}`).slice(0, 64)
    const name = (rawName || id).slice(0, 64)
    tunnels.push({ id, name, localHost, localPort, serverPort })
  }

  return { ok: true, vkey: vkeyCheck.vkey, npsServer, bridgePort, tunnels, skippedInvalid }
}

// ── DSH 遗留 npc 进程检测 ────────────────────────────────────────────────────

export interface ProcessInfo {
  pid: number
  command: string
}

/** 解析 `ps -axo pid=,command=` 的输出。 */
export function parsePsOutput(stdout: string): ProcessInfo[] {
  const out: ProcessInfo[] = []
  for (const line of String(stdout ?? '').split(/\r?\n/)) {
    const match = /^\s*(\d+)\s+(.*)$/.exec(line)
    if (!match) continue
    const pid = Number(match[1])
    const command = match[2].trim()
    if (Number.isInteger(pid) && pid > 0 && command) out.push({ pid, command })
  }
  return out
}

/**
 * 命令行是否匹配 DSH nps-manager 的遗留 npc。
 *
 * 严格口径（宁可漏报也不误杀）：
 * * 可执行文件本身必须叫 `npc`（排除 `grep nps-manager/bin/npc`、`sh -c …` 之类无关进程）；
 * * 且命令行里含 `nps-manager/bin/npc` 或 `dsh-control-npc.conf`；
 * * 本插件自己的 npc 用私有临时目录（mkdtemp 前缀 `orca-nps-`），一律排除。
 */
export function isLegacyNpcCommand(command: string): boolean {
  const cmd = String(command ?? '').trim()
  if (!cmd) return false
  if (cmd.includes('orca-nps-')) return false
  const executable = cmd.split(/\s+/)[0] ?? ''
  const executableName = executable.split('/').pop() ?? ''
  if (executableName !== 'npc') return false
  return cmd.includes('nps-manager/bin/npc') || cmd.includes('dsh-control-npc.conf')
}

/** 从进程列表里找出 DSH 遗留 npc 的 pid（排除本插件自身 pid / 本插件 npc pid）。 */
export function findLegacyNpcPids(processes: ProcessInfo[], excludePids: Array<number | null | undefined> = []): number[] {
  const excluded = new Set<number>()
  for (const pid of excludePids) {
    if (typeof pid === 'number' && Number.isFinite(pid)) excluded.add(pid)
  }
  const pids = new Set<number>()
  for (const proc of processes) {
    if (excluded.has(proc.pid)) continue
    if (isLegacyNpcCommand(proc.command)) pids.add(proc.pid)
  }
  return [...pids].sort((a, b) => a - b)
}

export const LEGACY_NPC_HINT =
  '检测到 DSH 遗留 npc 还在使用同一 vkey：同一 vkey 同时跑两个 npc 会互相顶下线、隧道反复断线，请停止遗留 npc（只停止匹配到的 DSH nps-manager 进程）。'

/** 停止遗留 npc 的依赖（注入以便离线测试）。 */
export interface StopLegacyDeps {
  signalProcess(pid: number, signal: NodeJS.Signals): void
  isProcessAlive(pid: number): boolean
  sleep(ms: number): Promise<void>
  timeoutMs: number
  pollMs: number
}

export interface StopLegacyResult {
  /** 已尝试停止的 pid。 */
  stopped: number[]
  /** 停止后仍存活的 pid。 */
  remaining: number[]
}

/**
 * 对每个给定的遗留 pid 先 SIGTERM，短暂等待；仍未退出才 SIGKILL，再等一轮。
 * 只对调用方传入（且已由 findLegacyNpcPids 匹配过）的 pid 发信号，不触碰其它进程。
 */
export async function stopLegacyProcesses(pids: number[], deps: StopLegacyDeps): Promise<StopLegacyResult> {
  const stopped: number[] = []
  const remaining: number[] = []
  for (const pid of pids) {
    try {
      deps.signalProcess(pid, 'SIGTERM')
      stopped.push(pid)
    } catch {
      // 进程已不存在：视为已停止
      if (deps.isProcessAlive(pid)) remaining.push(pid)
      continue
    }
    const maxPolls = Math.max(1, Math.ceil(deps.timeoutMs / Math.max(1, deps.pollMs)))
    for (let i = 0; i < maxPolls && deps.isProcessAlive(pid); i += 1) {
      await deps.sleep(deps.pollMs)
    }
    if (deps.isProcessAlive(pid)) {
      try {
        deps.signalProcess(pid, 'SIGKILL')
      } catch {
        // ignore
      }
      for (let i = 0; i < maxPolls && deps.isProcessAlive(pid); i += 1) {
        await deps.sleep(deps.pollMs)
      }
    }
    if (deps.isProcessAlive(pid)) remaining.push(pid)
  }
  return { stopped, remaining }
}
