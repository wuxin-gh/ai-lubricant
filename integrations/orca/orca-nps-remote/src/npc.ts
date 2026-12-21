// npc 进程管理：单进程、多隧道（配置文件模式）。
//
// 职责边界：
// * 只管理本插件自己 spawn 的 npc（不碰主人已有的 DSH npc 或其他进程）；
// * 配置文件写到私有目录（0700 目录 + 0600 文件），不是共享 /tmp 固定文件名；
// * 停止时先 SIGTERM，超时再 SIGKILL，然后删除配置（vkey 不留在磁盘上）；
// * 所有日志行都过 `redact`，vkey 不会出现在状态、日志、错误里。
//
// 依赖（spawn / 文件 / 时钟 / 探测）全部通过 `NpcDeps` 注入，测试可以完全离线跑。
import { buildNpcConfig, redact, type NpcConfigInput } from './config'

export type NpcState = 'stopped' | 'starting' | 'online' | 'reconnecting' | 'failed'

export interface NpcSpawnSpec {
  /** npc 可执行文件绝对路径。 */
  binary: string
  /** 参数数组（vkey 只在配置文件里，不出现在 argv）。 */
  args: string[]
  /** 子进程环境（不注入任何凭据）。 */
  env: Record<string, string | undefined>
}

export interface NpcChildHandle {
  pid: number | null
  onStdout(handler: (chunk: string) => void): void
  onStderr(handler: (chunk: string) => void): void
  onExit(handler: (code: number | null, signal: string | null) => void): void
  onError(handler: (error: Error) => void): void
  kill(signal: NodeJS.Signals): void
  /** 进程是否已经退出（停止时用于避免对已退出进程误发 SIGKILL）。 */
  isExited(): boolean
}

export interface NpcPrivateFile {
  /** 私有目录（0700）。 */
  dir: string
  /** 配置文件绝对路径（0600）。 */
  path: string
}

export interface NpcDeps {
  spawn(spec: NpcSpawnSpec): NpcChildHandle
  /** 创建私有目录并写入配置文件（0600）。 */
  writePrivateConfig(content: string): Promise<NpcPrivateFile>
  /** 删除私有目录（含配置）。 */
  removePrivateConfig(dir: string): Promise<void>
  now?: () => number
  /** SIGTERM 后等多久再 SIGKILL。 */
  killTimeoutMs?: number
  /** 最多保留多少行日志。 */
  maxLogLines?: number
  /**
   * 运行时记录回调：npc 成功启动后报告 `{ pid, confDir }`（confDir 是含 vkey 的私有配置目录），
   * 停止/清理后报告 `{ pid: null, confDir: null }`。
   * worker 据此把记录写进插件 storage，供重启时识别并清理遗留的本插件 npc 孤儿进程，
   * 避免误杀无关进程。
   */
  onRuntime?: (record: { pid: number | null; confDir: string | null }) => void
  log?: (message: string) => void
}

export interface NpcRuntimeStatus {
  state: NpcState
  pid: number | null
  startedAt: number | null
  onlineAt: number | null
  lastError: string
  retries: number
  lines: string[]
}

/** npc 0.26.x 的日志关键字。文件模式启动会打印「配置文件模式启动」。 */
const ONLINE_PATTERN = /Successful connection with server|成功连接到服务器|successful connection to server/i
const RECONNECT_PATTERN = /Reconnecting|connection server failed|Error data from server|Accept server data error|reconnect/i
const VKEY_FAIL_PATTERN = /client verification failed|verify fail|vkey|密钥/i

/** 把 npc 的原始错误翻成能看懂的一句话（保留原始行，但已脱敏）。 */
export function explainNpcLine(line: string): string {
  const raw = line.replace(/^.*?\]\s*/, '').slice(0, 240)
  if (/no such host|lookup .* failed|server misbehaving/i.test(line)) {
    return `域名解析失败：本机 DNS 查不到这个服务端地址，确认域名拼写或改用 IP。原始：${raw}`
  }
  if (/\bEOF\b/.test(line)) {
    return `服务端主动断开：通常是客户端 vkey 与该服务端不匹配，或 bridge 端口填错。原始：${raw}`
  }
  if (/i\/o timeout/i.test(line)) {
    return `连接超时：该端口可能不是 NPS 的 bridge 端口。原始：${raw}`
  }
  if (/connection refused/i.test(line)) {
    return `连接被拒绝：该端口上没有服务在监听，bridge 端口可能填错。原始：${raw}`
  }
  if (/permission denied/i.test(line)) {
    return `权限被拒：npc 没有执行权限，检查「npc 二进制路径」的权限。原始：${raw}`
  }
  if (VKEY_FAIL_PATTERN.test(line) && /error|fail|错误|失败/i.test(line)) {
    return `鉴权失败：vkey 可能不对，或该客户端在服务端没开 config_conn_allow。原始：${raw}`
  }
  return raw
}

export class NpcManager {
  private deps: NpcDeps
  private child: NpcChildHandle | null = null
  private file: NpcPrivateFile | null = null
  private vkey = ''
  private activeTunnelIds: string[] = []
  private status: NpcRuntimeStatus = {
    state: 'stopped',
    pid: null,
    startedAt: null,
    onlineAt: null,
    lastError: '',
    retries: 0,
    lines: []
  }
  private onChange: () => void = () => {}

  constructor(deps: NpcDeps) {
    this.deps = deps
  }

  private now(): number {
    return this.deps.now ? this.deps.now() : Date.now()
  }

  onStatusChange(handler: () => void): void {
    this.onChange = handler
  }

  get running(): boolean {
    return this.child !== null
  }

  getStatus(): NpcRuntimeStatus & { activeTunnelIds: string[] } {
    return { ...this.status, lines: [...this.status.lines], activeTunnelIds: [...this.activeTunnelIds] }
  }

  private set(patch: Partial<NpcRuntimeStatus>): void {
    Object.assign(this.status, patch)
    try {
      this.onChange()
    } catch {
      // 通知失败不影响业务
    }
  }

  private pushLine(line: string): void {
    const safe = redact(line, this.vkey).slice(0, 600)
    this.status.lines.push(safe)
    const max = this.deps.maxLogLines ?? 400
    if (this.status.lines.length > max) this.status.lines.splice(0, this.status.lines.length - max)
  }

  /**
   * 按给定隧道与配置启动 npc。已在运行会先停掉（切换配置）。
   * 返回 `{ ok, message }`；失败时状态是 `failed`，`lastError` 给原因。
   */
  async start(input: {
    binary: string
    config: NpcConfigInput
  }): Promise<{ ok: boolean; message: string }> {
    await this.stop()
    const built = buildNpcConfig(input.config)
    if (!built.ok) {
      this.set({ state: 'failed', lastError: built.message, pid: null, startedAt: null, onlineAt: null, retries: 0, lines: [] })
      return { ok: false, message: built.message }
    }
    this.vkey = input.config.vkey
    let file: NpcPrivateFile
    try {
      file = await this.deps.writePrivateConfig(built.content)
    } catch (error) {
      const message = `写 npc 配置失败：${redact(String(error), this.vkey)}`
      this.set({ state: 'failed', lastError: message, pid: null, startedAt: null, onlineAt: null, retries: 0, lines: [] })
      return { ok: false, message }
    }
    this.file = file
    this.activeTunnelIds = input.config.tunnels.map((tunnel) => tunnel.id)
    this.status = { state: 'starting', pid: null, startedAt: this.now(), onlineAt: null, lastError: '', retries: 0, lines: [] }
    this.pushLine(`[插件] npc 配置：${input.config.tunnels.length} 条隧道，服务端 ${input.config.domain}:${input.config.bridgePort}`)
    this.pushLine(`[插件] 配置文件：${file.path}（0600，停止时删除）`)
    this.set({})

    let child: NpcChildHandle
    try {
      child = this.deps.spawn({
        binary: input.binary,
        // vkey 不在 argv 里：只通过配置文件传给 npc
        args: [`-config=${file.path}`, '-log=stdout', '-log_level=7'],
        env: { ...process.env, NPC_CONFIG_PATH: file.path }
      })
    } catch (error) {
      const message = `启动 npc 失败：${redact(error instanceof Error ? error.message : String(error), this.vkey)}`
      this.set({ state: 'failed', lastError: message, pid: null })
      await this.cleanupFile()
      return { ok: false, message }
    }
    this.child = child
    this.set({ pid: child.pid })
    this.deps.onRuntime?.({ pid: child.pid, confDir: file.dir })

    const onData = (chunk: string): void => {
      for (const line of String(chunk).split(/\r?\n/)) {
        const trimmed = line.trim()
        if (!trimmed) continue
        this.pushLine(trimmed)
        this.track(trimmed)
      }
    }
    child.onStdout(onData)
    child.onStderr(onData)
    child.onError((error) => {
      const message = `npc 进程错误：${redact(error.message, this.vkey)}`
      this.set({ state: 'failed', lastError: message })
    })
    child.onExit((code, signal) => {
      const wasRunning = this.child === child
      if (wasRunning) this.child = null
      const detail = signal ? `signal=${signal}` : `code=${code}`
      // 停止流程里主动 kill 的那次退出不算异常：stop() 已经把状态置为 stopped。
      if (this.status.state === 'stopped') return
      // 异常退出：本插件的 npc 进程没了，运行时记录作废（下次启动会重写）。
      this.deps.onRuntime?.({ pid: null, confDir: null })
      this.set({
        state: this.status.state === 'failed' ? 'failed' : 'reconnecting',
        pid: null,
        lastError: this.status.lastError || `npc 进程退出（${detail}），若仍在期望运行请检查日志`
      })
      void this.cleanupFile()
    })
    return { ok: true, message: 'npc 已启动，正在连接服务端' }
  }

  /** 状态完全依据 npc 自己的日志（不猜）。 */
  private track(line: string): void {
    if (ONLINE_PATTERN.test(line)) {
      this.set({ state: 'online', onlineAt: this.now(), lastError: '' })
      return
    }
    if (RECONNECT_PATTERN.test(line)) {
      this.set({ state: 'reconnecting', retries: this.status.retries + 1, lastError: this.status.lastError || explainNpcLine(line) })
      return
    }
    // 先把具体错误（拒绝/超时/EOF/解析失败）翻成人话存起来，后面的「Reconnecting...」不会覆盖它。
    if (/\bError\b|错误|connection refused|i\/o timeout|\bEOF\b|no such host|lookup .* failed|server misbehaving/i.test(line)) {
      const explained = explainNpcLine(line)
      if (explained && explained !== line.replace(/^.*?\]\s*/, '').slice(0, 240)) {
        this.set({ lastError: explained })
      }
    }
    if (/Error|错误/.test(line) && VKEY_FAIL_PATTERN.test(line)) {
      this.set({ state: 'failed', lastError: explainNpcLine(line) })
    }
  }

  private async cleanupFile(): Promise<void> {
    const file = this.file
    this.file = null
    if (!file) return
    try {
      await this.deps.removePrivateConfig(file.dir)
    } catch {
      // 删不掉的临时目录不影响状态；下次启动会用新目录。
    }
  }

  /** 优雅停止：SIGTERM → 超时 SIGKILL → 删除配置文件。 */
  async stop(): Promise<{ ok: boolean; message: string }> {
    const child = this.child
    this.child = null
    this.set({ state: 'stopped', pid: null, onlineAt: null, activeTunnelIds: [] } as Partial<NpcRuntimeStatus>)
    this.activeTunnelIds = []
    if (child) {
      try {
        child.kill('SIGTERM')
      } catch {
        // 已经退出
      }
      // 等待退出（真实进程一般很快）；超时仍未退出才 SIGKILL，避免对已退出进程误发。
      const timeout = this.deps.killTimeoutMs ?? 3000
      const deadline = Date.now() + timeout
      while (!child.isExited() && Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, 20))
      }
      if (!child.isExited()) {
        try {
          child.kill('SIGKILL')
        } catch {
          // ignore
        }
      }
    }
    await this.cleanupFile()
    this.deps.onRuntime?.({ pid: null, confDir: null })
    this.pushLine('[插件] npc 已停止')
    return { ok: true, message: 'npc 已停止' }
  }

  /** 更新 EOF/退出后残留的错误文案用；测试与诊断用。 */
  appendNote(note: string): void {
    this.pushLine(`[插件] ${note}`)
    this.set({})
  }
}
