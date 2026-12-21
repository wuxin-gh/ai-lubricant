// 业务核心：隧道 CRUD、npc 启动/停止、一键暴露本机 Orca、生成配对链接、诊断。
//
// 与文件 / 进程 / 网络等副作用全部通过 `NpsDeps` 注入，测试可完全离线跑
// （见 src/service.test.ts）；worker 只负责把 `orca` 对象接到这里的实现上。
//
// 凭据边界：
// * vkey 只经 `getVkey/setVkey/deleteVkey`（生产实现 → orca.secrets），除生成配置文件外
//   不在任何地方出现；
// * 快照只暴露 `hasVkey` 布尔值；
// * 配对链接只在 `generatePairing` 返回里出现，不写 storage、不写日志。
import {
  bridgeAddress,
  normalizeDomain,
  parsePort,
  remoteAddress,
  validateVkey
} from './config'
import {
  DEFAULT_LEGACY_CONFIG_PATH,
  LEGACY_NPC_HINT,
  findLegacyNpcPids,
  parseLegacyConfigText,
  stopLegacyProcesses,
  type ProcessInfo
} from './legacy'
import { NpcManager } from './npc'
import {
  endpointMismatch,
  parsePairDevicesOutput,
  parsePairOutput,
  validateWebClientUrl,
  type PairRunner
} from './pair'
import { shortcutOrigin, validateShortcutUrl } from './shortcuts'
import type { NpcDeps } from './npc'
import type {
  ExposeOrcaInput,
  ExposeOrcaOutput,
  GeneratePairingOutput,
  OrcaConnectPreview,
  OrcaDevicesOutput,
  RuntimeCapabilityView,
  ShortcutInput,
  ShortcutRecord,
  ShortcutRow,
  LegacyImportOutput,
  LegacyNpcStatus,
  NpcStatus,
  OkOutput,
  RuntimeHealthOutput,
  SaveVkeyOutput,
  SettingsView,
  Snapshot,
  StopLegacyNpcOutput,
  ToggleTunnelInput,
  TunnelInput,
  TunnelRecord,
  TunnelRow
} from './protocol'

export const VKEY_SECRET = 'nps-client-vkey'
export const STORAGE_TUNNELS = 'nps.tunnels'
export const STORAGE_SHORTCUTS = 'nps.shortcuts'

/** 一键暴露本机 Orca 使用固定 id，便于识别/覆盖。 */
export const ORCA_TUNNEL_ID = 'orca-self'

export const DEFAULT_SETTINGS: SettingsView = {
  npsDomain: 'xxx.21497624.xyz',
  bridgePort: 8024,
  npcPath: '/Users/wuxin/Documents/deepseek-harness/default-workspace/nps-manager/bin/npc',
  orcaLocalPort: 6768,
  orcaBinary: '',
  legacyConfigPath: DEFAULT_LEGACY_CONFIG_PATH
}

const NPC_STATE_LABELS: Record<NpcStatus['state'], string> = {
  stopped: '已停止',
  starting: '连接中',
  online: '在线',
  reconnecting: '重连中',
  failed: '失败'
}

export function npcStateLabel(state: NpcStatus['state']): string {
  return NPC_STATE_LABELS[state] ?? '未知'
}

/** 当前 Orca 插件宿主真实具备的能力边界（不伪装不存在的 HTTP / QR / open 能力）。 */
export const RUNTIME_CAPABILITIES: RuntimeCapabilityView = {
  httpApiHost: false,
  dynamicQrImage: false,
  externalOpen: true
}

export interface NpsDeps {
  getSettings(): Promise<SettingsView>
  getVkey(): Promise<string>
  setVkey(vkey: string): Promise<void>
  deleteVkey(): Promise<void>
  readTunnels(): Promise<TunnelRecord[]>
  writeTunnels(tunnels: TunnelRecord[]): Promise<void>
  readShortcuts?(): Promise<ShortcutRecord[]>
  writeShortcuts?(shortcuts: ShortcutRecord[]): Promise<void>
  /** 探测 host:port 是否可达（本地诊断）。 */
  probePort(host: string, port: number): Promise<boolean>
  /** 判断文件是否存在（npc / orca 可执行）。 */
  fileExists(path: string): Promise<boolean>
  /** 构造 NpcManager 用的依赖（spawn / 私有文件 / 时钟）。 */
  npcDeps: NpcDeps
  /** 跑 `orca pair …`。 */
  runPair: PairRunner
  /** 读取旧 DSH nps-manager 的 config.json（只在主人点击导入时调用）。 */
  readLegacyConfig(path: string): Promise<string>
  /** 列出系统进程（pid + 命令行），用于检测 DSH 遗留 npc。 */
  listProcesses(): Promise<ProcessInfo[]>
  /** 给指定 pid 发信号（SIGTERM / SIGKILL）；进程不存在时抛错。 */
  signalProcess(pid: number, signal: NodeJS.Signals): void
  /** 进程是否仍存活（用于等待 SIGTERM 生效后决定是否 SIGKILL）。 */
  isProcessAlive(pid: number): boolean
  /** 可注入的等待（测试用）。 */
  sleep?: (ms: number) => Promise<void>
  /** 可注入的自身 pid（默认 process.pid）。 */
  selfPid?: () => number
  /** 遗留 npc 停止的 SIGTERM→SIGKILL 超时（毫秒）。 */
  legacyKillTimeoutMs?: number
  now?: () => number
  randomId?: () => string
  onChange?: () => void
  log?: (message: string) => void
}

function randomHex(len = 6): string {
  const bytes = new Uint8Array(len)
  globalThis.crypto.getRandomValues(bytes)
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
}

function slug(name: string): string {
  const cleaned = String(name ?? '')
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_.-]+/g, '-')
    .replace(/^[-.]+|[-.]+$/g, '')
    .slice(0, 32)
  return cleaned
}

export class NpsService {
  private deps: NpsDeps
  private npc: NpcManager

  constructor(deps: NpsDeps) {
    this.deps = deps
    this.npc = new NpcManager(deps.npcDeps)
    this.npc.onStatusChange(() => this.changed())
  }

  private now(): number {
    return this.deps.now ? this.deps.now() : Date.now()
  }

  private changed(): void {
    try {
      this.deps.onChange?.()
    } catch {
      // 通知失败不影响业务
    }
  }

  /** 停 worker 时用：优雅关闭本插件启动的 npc（不影响其它进程）。 */
  async shutdown(): Promise<void> {
    await this.npc.stop()
  }

  async settingsView(): Promise<SettingsView> {
    return this.deps.getSettings()
  }

  // ── vkey ──────────────────────────────────────────────────────────────────
  async saveVkey(raw: string): Promise<SaveVkeyOutput> {
    const result = validateVkey(raw)
    if (!result.ok) return { ok: false, message: result.message, hasVkey: await this.hasVkey() }
    await this.deps.setVkey(result.vkey)
    this.changed()
    return { ok: true, message: 'vkey 已保存到加密 secrets（不会回显、不进日志、不进普通 storage）', hasVkey: true }
  }

  async clearVkey(): Promise<SaveVkeyOutput> {
    await this.deps.deleteVkey()
    this.changed()
    return { ok: true, message: '已清除 vkey', hasVkey: false }
  }

  private async hasVkey(): Promise<boolean> {
    return Boolean((await this.deps.getVkey()).trim())
  }

  // ── 快照 ──────────────────────────────────────────────────────────────────
  async snapshot(options: { probe?: boolean } = {}): Promise<Snapshot> {
    const settings = await this.settingsView()
    const tunnels = await this.deps.readTunnels()
    const npcStatus = this.npc.getStatus()
    const activeIds = new Set(npcStatus.activeTunnelIds)

    let orcaReachable = false
    if (options.probe) {
      orcaReachable = await this.deps.probePort('127.0.0.1', settings.orcaLocalPort).catch(() => false)
    }

    const rows: TunnelRow[] = []
    for (const tunnel of tunnels) {
      let localReachable = false
      if (options.probe) {
        localReachable = await this.deps.probePort(tunnel.localHost || '127.0.0.1', tunnel.localPort).catch(() => false)
      }
      rows.push({
        ...tunnel,
        active: activeIds.has(tunnel.id),
        localReachable,
        remoteAddress: remoteAddress(settings.npsDomain, tunnel.serverPort)
      })
    }

    const legacyNpc = await this.detectLegacyNpc(npcStatus.pid)
    const shortcuts = await this.shortcutRows()

    const orcaTunnel = tunnels.find((tunnel) => tunnel.id === ORCA_TUNNEL_ID)
    return {
      hasVkey: await this.hasVkey(),
      tunnels: rows,
      npc: {
        state: npcStatus.state,
        stateLabel: npcStateLabel(npcStatus.state),
        pid: npcStatus.pid,
        startedAt: npcStatus.startedAt,
        onlineAt: npcStatus.onlineAt,
        lastError: npcStatus.lastError,
        retries: npcStatus.retries,
        activeTunnelIds: npcStatus.activeTunnelIds,
        logs: npcStatus.lines.slice(-120)
      },
      settings,
      orcaRemoteAddress: orcaTunnel ? remoteAddress(settings.npsDomain, orcaTunnel.serverPort) : '',
      orcaLocalReachable: orcaReachable,
      legacyNpc,
      shortcuts,
      capabilities: { ...RUNTIME_CAPABILITIES },
      error: '',
      fetchedAt: this.now()
    }
  }

  // ── 快捷入口（普通 http/https，无凭据） ─────────────────────────────────────
  private async readShortcutRecords(): Promise<ShortcutRecord[]> {
    if (!this.deps.readShortcuts) return []
    try {
      const list = await this.deps.readShortcuts()
      return Array.isArray(list) ? list : []
    } catch {
      return []
    }
  }

  private async writeShortcutRecords(records: ShortcutRecord[]): Promise<boolean> {
    if (!this.deps.writeShortcuts) return false
    await this.deps.writeShortcuts(records)
    return true
  }

  private async shortcutRows(): Promise<ShortcutRow[]> {
    const records = await this.readShortcutRecords()
    return [...records]
      .sort((a, b) => (a.order - b.order) || (a.createdAt - b.createdAt))
      .map((record) => ({
        id: record.id,
        title: record.title,
        description: record.description,
        enabled: record.enabled,
        order: record.order,
        origin: shortcutOrigin(record.url) || '（链接无效）'
      }))
  }

  private static normalizeShortcutOrder(records: ShortcutRecord[]): ShortcutRecord[] {
    return [...records]
      .sort((a, b) => (a.order - b.order) || (a.createdAt - b.createdAt))
      .map((record, index) => ({ ...record, order: index }))
  }

  async saveShortcut(input: ShortcutInput): Promise<OkOutput> {
    const title = String(input?.title ?? '').trim().slice(0, 64)
    if (!title) return { ok: false, message: '快捷入口名称不能为空' }
    const checked = validateShortcutUrl(String(input?.url ?? ''))
    if (!checked.ok) return { ok: false, message: checked.message }
    const description = String(input?.description ?? '').trim().slice(0, 200)
    const records = await this.readShortcutRecords()
    const now = this.now()
    const id = String(input?.id ?? '').trim()
    if (id) {
      const index = records.findIndex((record) => record.id === id)
      if (index < 0) return { ok: false, message: '没有这条快捷入口' }
      const existing = records[index]
      records[index] = {
        ...existing,
        title,
        url: checked.url,
        description: input.description === undefined ? existing.description : description,
        enabled: input.enabled === undefined ? existing.enabled : Boolean(input.enabled),
        updatedAt: now
      }
      if (!(await this.writeShortcutRecords(NpsService.normalizeShortcutOrder(records)))) {
        return { ok: false, message: '快捷入口存储不可用，未保存' }
      }
      this.changed()
      return { ok: true, message: `已更新快捷入口「${title}」` }
    }
    const usedIds = new Set(records.map((record) => record.id))
    let newId = `link-${randomHex(3)}`
    for (let i = 0; i < 5 && usedIds.has(newId); i += 1) newId = `link-${randomHex(3)}`
    if (usedIds.has(newId)) return { ok: false, message: '生成快捷入口 id 失败，请重试' }
    const order = records.reduce((max, record) => Math.max(max, record.order), -1) + 1
    const record: ShortcutRecord = {
      id: newId,
      title,
      url: checked.url,
      description,
      enabled: input.enabled !== false,
      order,
      createdAt: now,
      updatedAt: now
    }
    records.push(record)
    if (!(await this.writeShortcutRecords(NpsService.normalizeShortcutOrder(records)))) {
      return { ok: false, message: '快捷入口存储不可用，未保存' }
    }
    this.changed()
    return { ok: true, message: `已添加快捷入口「${title}」` }
  }

  async deleteShortcut(input: { id: string }): Promise<OkOutput> {
    const records = await this.readShortcutRecords()
    const index = records.findIndex((record) => record.id === input?.id)
    if (index < 0) return { ok: false, message: '没有这条快捷入口' }
    const [removed] = records.splice(index, 1)
    if (!(await this.writeShortcutRecords(NpsService.normalizeShortcutOrder(records)))) {
      return { ok: false, message: '快捷入口存储不可用，未删除' }
    }
    this.changed()
    return { ok: true, message: `已删除快捷入口「${removed?.title ?? input.id}」` }
  }

  async toggleShortcut(input: { id: string; enabled: boolean }): Promise<OkOutput> {
    const records = await this.readShortcutRecords()
    const record = records.find((item) => item.id === input?.id)
    if (!record) return { ok: false, message: '没有这条快捷入口' }
    record.enabled = Boolean(input.enabled)
    record.updatedAt = this.now()
    if (!(await this.writeShortcutRecords(records))) {
      return { ok: false, message: '快捷入口存储不可用，未修改' }
    }
    this.changed()
    return { ok: true, message: `已${record.enabled ? '启用' : '停用'}快捷入口「${record.title}」` }
  }

  async moveShortcut(input: { id: string; direction: 'up' | 'down' }): Promise<OkOutput> {
    const records = NpsService.normalizeShortcutOrder(await this.readShortcutRecords())
    const index = records.findIndex((record) => record.id === input?.id)
    if (index < 0) return { ok: false, message: '没有这条快捷入口' }
    const target = input.direction === 'up' ? index - 1 : index + 1
    if (target < 0 || target >= records.length) {
      return { ok: true, message: input.direction === 'up' ? '已经在最前' : '已经在最后' }
    }
    const [moved] = records.splice(index, 1)
    records.splice(target, 0, moved)
    // 已按目标顺序排好，直接重编号；不能再按旧 order 排序，否则会还原。
    const reordered = records.map((record, position) => ({ ...record, order: position, updatedAt: this.now() }))
    if (!(await this.writeShortcutRecords(reordered))) {
      return { ok: false, message: '快捷入口存储不可用，未移动' }
    }
    this.changed()
    return { ok: true, message: `已${input.direction === 'up' ? '上移' : '下移'}快捷入口「${moved.title}」` }
  }

  /** 仅在用户手势点击「打开」或编辑表单时按需取回完整 URL；不进入快照。 */
  async getShortcutUrl(input: { id: string; forEdit?: boolean }): Promise<{ ok: boolean; message: string; url: string }> {
    const records = await this.readShortcutRecords()
    const record = records.find((item) => item.id === input?.id)
    if (!record) return { ok: false, message: '没有这条快捷入口', url: '' }
    if (!record.enabled && !input?.forEdit) return { ok: false, message: '这条快捷入口已停用，请先启用', url: '' }
    const checked = validateShortcutUrl(record.url)
    if (!checked.ok) return { ok: false, message: `已保存的链接无效：${checked.message}`, url: '' }
    return { ok: true, message: '', url: checked.url }
  }

  // ── 隧道 CRUD ───────────────────────────────────────────────────────────────
  private validateTunnel(input: TunnelInput): { ok: true; record: Omit<TunnelRecord, 'createdAt' | 'updatedAt'> } | { ok: false; message: string } {
    const name = (input.name ?? '').trim()
    if (!name) return { ok: false, message: '隧道名称不能为空' }
    const localHost = (input.localHost ?? '127.0.0.1').trim() || '127.0.0.1'
    if (!normalizeDomain(localHost).ok) return { ok: false, message: '本地地址非法' }
    const localPort = parsePort(input.localPort)
    if (localPort === null) return { ok: false, message: '本地端口非法（需 1..65535）' }
    const serverPort = parsePort(input.serverPort)
    if (serverPort === null) return { ok: false, message: '服务端端口非法（需 1..65535）' }
    const id = (input.id ?? '').trim() || `${slug(name) || 'tunnel'}-${randomHex(3)}`
    return {
      ok: true,
      record: {
        id,
        name: name.slice(0, 64),
        localHost,
        localPort,
        serverPort,
        enabled: input.enabled !== false
      }
    }
  }

  async saveTunnel(input: TunnelInput): Promise<OkOutput> {
    const checked = this.validateTunnel(input)
    if (!checked.ok) return { ok: false, message: checked.message }
    const tunnels = await this.deps.readTunnels()
    const clash = tunnels.find((tunnel) => tunnel.id !== checked.record.id && tunnel.serverPort === checked.record.serverPort)
    if (clash) {
      return { ok: false, message: `服务端端口 ${checked.record.serverPort} 已被「${clash.name}」占用` }
    }
    const index = tunnels.findIndex((tunnel) => tunnel.id === checked.record.id)
    const existing = index >= 0 ? tunnels[index] : undefined
    const record: TunnelRecord = {
      ...checked.record,
      createdAt: existing?.createdAt ?? this.now(),
      updatedAt: this.now()
    }
    if (index >= 0) tunnels[index] = record
    else tunnels.push(record)
    await this.deps.writeTunnels(tunnels)
    this.changed()
    // 配置变了：若 npc 正在跑，重启以应用新配置（只重启本插件的 npc）。
    const restart = await this.restartIfRunning(tunnels)
    return {
      ok: true,
      message: index >= 0 ? `已更新隧道「${record.name}」${restart ? '，npc 已按新配置重启' : ''}` : `已新增隧道「${record.name}」${restart ? '，npc 已按新配置重启' : ''}`
    }
  }

  async deleteTunnel(input: { id: string }): Promise<OkOutput> {
    const tunnels = await this.deps.readTunnels()
    const index = tunnels.findIndex((tunnel) => tunnel.id === input.id)
    if (index < 0) return { ok: false, message: '没有这条隧道' }
    const [removed] = tunnels.splice(index, 1)
    await this.deps.writeTunnels(tunnels)
    this.changed()
    const restart = await this.restartIfRunning(tunnels)
    return { ok: true, message: `已删除隧道「${removed?.name ?? input.id}」${restart ? '，npc 已按新配置重启' : ''}` }
  }

  async toggleTunnel(input: ToggleTunnelInput): Promise<OkOutput> {
    const tunnels = await this.deps.readTunnels()
    const tunnel = tunnels.find((item) => item.id === input.id)
    if (!tunnel) return { ok: false, message: '没有这条隧道' }
    tunnel.enabled = input.enabled
    tunnel.updatedAt = this.now()
    await this.deps.writeTunnels(tunnels)
    this.changed()
    const restart = await this.restartIfRunning(tunnels)
    return { ok: true, message: `已${input.enabled ? '启用' : '停用'}「${tunnel.name}」${restart ? '，npc 已按新配置重启' : ''}` }
  }

  // ── npc 启停 ────────────────────────────────────────────────────────────────
  private async restartIfRunning(tunnels: TunnelRecord[]): Promise<boolean> {
    if (!this.npc.running) return false
    const result = await this.startNpc()
    return result.ok && tunnels.some((tunnel) => tunnel.enabled)
  }

  async startNpc(): Promise<OkOutput> {
    const settings = await this.settingsView()
    const vkey = (await this.deps.getVkey()).trim()
    if (!vkey) return { ok: false, message: '还没有保存 vkey：先在面板里填入客户端 vkey' }
    if (!settings.npcPath) return { ok: false, message: '没有配置 npc 二进制路径' }
    if (!(await this.deps.fileExists(settings.npcPath))) {
      return { ok: false, message: `找不到 npc 二进制：${settings.npcPath}` }
    }
    const tunnels = (await this.deps.readTunnels()).filter((tunnel) => tunnel.enabled)
    if (!tunnels.length) return { ok: false, message: '没有启用的隧道' }
    const domain = normalizeDomain(settings.npsDomain)
    if (!domain.ok) return { ok: false, message: domain.message }
    // 同一 vkey 只留一个 npc：检测到 DSH 遗留 npc 时保守阻止启动，由主人明确停止后再启动。
    const legacy = await this.detectLegacyNpc(this.npc.getStatus().pid)
    if (legacy.present) {
      return {
        ok: false,
        message: `检测到 DSH 遗留 npc（pid ${legacy.pids.join('、')}）还在运行：请先在面板「停止遗留 npc」后再启动，避免同一 vkey 两个 npc 互相顶下线`
      }
    }
    const result = await this.npc.start({
      binary: settings.npcPath,
      config: {
        domain: domain.host,
        bridgePort: settings.bridgePort,
        vkey,
        tunnels: tunnels.map((tunnel) => ({
          id: tunnel.id,
          localHost: tunnel.localHost || '127.0.0.1',
          localPort: tunnel.localPort,
          serverPort: tunnel.serverPort
        }))
      }
    })
    return result
  }

  async stopNpc(): Promise<OkOutput> {
    const result = await this.npc.stop()
    return result
  }

  // ── 一键暴露本机 Orca ───────────────────────────────────────────────────────
  /**
   * 只把本机 Orca 端口作为隧道目标暴露出去，绝不改 Orca 任何配置。
   * 会确保存在 `orca-self` 隧道（localPort = 本机 Orca 端口，serverPort = 指定公网端口），
   * 然后启动 npc。启动后探测本地端口是否可达、npc 是否上线。
   *
   * 注意（面板需二次确认）：这会真正连公网 NPS 服务端。测试用假 npc，不触发真实网络。
   */
  async exposeOrca(input: ExposeOrcaInput): Promise<ExposeOrcaOutput> {
    const settings = await this.settingsView()
    const serverPort = parsePort(input.serverPort)
    if (serverPort === null) {
      return { ok: false, message: '公网端口非法（需 1..65535，且必须与配对 --address 的端口一致）', remoteAddress: '', npcOnline: false, localReachable: false }
    }
    const localPort = input.localPort === undefined ? settings.orcaLocalPort : parsePort(input.localPort)
    if (localPort === null) {
      return { ok: false, message: '本机 Orca 端口非法', remoteAddress: '', npcOnline: false, localReachable: false }
    }
    const vkey = (await this.deps.getVkey()).trim()
    if (!vkey) {
      return { ok: false, message: '还没有保存 vkey：先填 vkey 再一键暴露', remoteAddress: '', npcOnline: false, localReachable: false }
    }
    const domain = normalizeDomain(settings.npsDomain)
    if (!domain.ok) {
      return { ok: false, message: domain.message, remoteAddress: '', npcOnline: false, localReachable: false }
    }
    if (!(await this.deps.fileExists(settings.npcPath))) {
      return { ok: false, message: `找不到 npc 二进制：${settings.npcPath}`, remoteAddress: '', npcOnline: false, localReachable: false }
    }

    // 先探测本地 Orca 端口是否可达（诊断用；不可达也允许继续，但会如实提示）。
    const localReachable = await this.deps.probePort('127.0.0.1', localPort).catch(() => false)

    // 确保 orca-self 隧道存在；serverPort 与其他隧道冲突则拦截。
    const tunnels = await this.deps.readTunnels()
    const clash = tunnels.find((tunnel) => tunnel.id !== ORCA_TUNNEL_ID && tunnel.serverPort === serverPort)
    if (clash) {
      return { ok: false, message: `公网端口 ${serverPort} 已被隧道「${clash.name}」占用`, remoteAddress: '', npcOnline: false, localReachable }
    }
    const existing = tunnels.find((tunnel) => tunnel.id === ORCA_TUNNEL_ID)
    const record: TunnelRecord = {
      id: ORCA_TUNNEL_ID,
      name: existing?.name ?? '本机 Orca',
      localHost: '127.0.0.1',
      localPort,
      serverPort,
      enabled: true,
      createdAt: existing?.createdAt ?? this.now(),
      updatedAt: this.now()
    }
    const index = tunnels.findIndex((tunnel) => tunnel.id === ORCA_TUNNEL_ID)
    if (index >= 0) tunnels[index] = record
    else tunnels.push(record)
    await this.deps.writeTunnels(tunnels)
    this.changed()

    const startResult = await this.startNpc()
    if (!startResult.ok) {
      return { ok: false, message: startResult.message, remoteAddress: remoteAddress(domain.host, serverPort), npcOnline: false, localReachable }
    }
    const npcOnline = await this.waitForOnline(8000)
    const address = remoteAddress(domain.host, serverPort)
    const notes: string[] = []
    notes.push(`已把本机 Orca（127.0.0.1:${localPort}）暴露到 ${address}`)
    notes.push(npcOnline ? 'npc 已确认上线' : 'npc 尚未确认上线（可能在重连，请看日志/服务端 config_conn_allow）')
    if (!localReachable) notes.push(`警告：本地 ${localPort} 端口当前不可达（Orca 可能没在这个端口运行）`)
    return { ok: true, message: notes.join('；'), remoteAddress: address, npcOnline, localReachable }
  }

  private async waitForOnline(timeoutMs: number): Promise<boolean> {
    const maxAttempts = Math.max(1, Math.ceil(timeoutMs / 150))
    // 固定次数轮询（fake npc 会同步置 online；真实 npc 一般 1~3 秒内上线）。
    for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
      const state = this.npc.getStatus().state
      if (state === 'online') return true
      if (state === 'failed') return false
      await new Promise((resolve) => setTimeout(resolve, 150))
    }
    return this.npc.getStatus().state === 'online'
  }

  // ── 生成配对链接 ────────────────────────────────────────────────────────────
  /**
   * 用 `orca pair --address <域名:serverPort> --json` 生成配对链接。
   * 只有主人主动点击才会调用；返回的凭据不落 storage、不写日志。
   * fail-closed：endpoint / webClientUrl 必须与本次暴露的 host:port 一致，否则不返回任何链接。
   */
  async generatePairing(): Promise<GeneratePairingOutput> {
    const settings = await this.settingsView()
    const tunnels = await this.deps.readTunnels()
    const orcaTunnel = tunnels.find((tunnel) => tunnel.id === ORCA_TUNNEL_ID)
    const empty: GeneratePairingOutput = {
      ok: false,
      message: '',
      address: '',
      pairingUrl: '',
      webClientUrl: '',
      endpoint: '',
      revokeHint: revokeHint()
    }
    if (!orcaTunnel || !orcaTunnel.enabled) {
      return { ...empty, message: '还没有启用一键暴露本机 Orca：先点「一键暴露本机 Orca」建立并启用隧道' }
    }
    const domain = normalizeDomain(settings.npsDomain)
    if (!domain.ok) return { ...empty, message: domain.message }
    const status = this.npc.getStatus()
    if (status.state !== 'online') {
      return { ...empty, message: `npc 还没上线（当前：${npcStateLabel(status.state)}），先启动隧道并确认在线再生成配对` }
    }
    if (!status.activeTunnelIds.includes(ORCA_TUNNEL_ID)) {
      return { ...empty, message: '当前运行的 npc 配置里没有包含 orca-self 隧道：请重启 npc 让新配置生效后再生成配对' }
    }
    const localReachable = await this.deps.probePort('127.0.0.1', orcaTunnel.localPort).catch(() => false)
    if (!localReachable) {
      return { ...empty, message: `本机 Orca 端口 ${orcaTunnel.localPort} 当前不可达：配对后也无法连接，请先确认本机 Orca 正在运行` }
    }
    const address = remoteAddress(domain.host, orcaTunnel.serverPort)
    let result
    try {
      result = await this.deps.runPair(['--address', address, '--json'], { timeoutMs: 30000 })
    } catch {
      // 不透传异常信息（可能含 CLI 路径/环境细节）。
      return { ...empty, address, message: '调用 orca pair 失败（无法启动 CLI 或超时）' }
    }
    if (result.code !== 0) {
      // 不展示 CLI stdout/stderr：输出里可能含配对凭据或本机路径。
      return { ...empty, address, message: `orca pair 退出码 ${result.code}（已隐藏 CLI 输出，避免泄露凭据）` }
    }
    const parsed = parsePairOutput(result.stdout || result.stderr)
    if (!parsed.ok) {
      return { ...empty, address, message: '无法从 orca pair 输出解析出配对链接' }
    }
    if (!/^orca:\/\/pair\?/.test(parsed.pairingUrl)) {
      return { ...empty, address, message: 'orca pair 返回的配对链接格式不符（应以 orca://pair? 开头）；已拒绝返回' }
    }
    if (!parsed.endpoint) {
      return { ...empty, address, message: 'orca pair 输出缺少 endpoint；为避免给出错误的远程入口，已拒绝返回链接' }
    }
    const mismatch = endpointMismatch(parsed.endpoint, domain.host, orcaTunnel.serverPort)
    if (mismatch) {
      return { ...empty, address, message: `orca pair endpoint 与实际隧道地址不一致（${mismatch}）；已拒绝返回链接` }
    }
    const webMismatch = validateWebClientUrl(parsed.webClientUrl, domain.host, orcaTunnel.serverPort)
    if (webMismatch) {
      return { ...empty, address, message: `orca pair 返回的网页链接无法确认指向本次隧道（${webMismatch}）；已拒绝返回链接` }
    }
    const message = '配对链接已生成（含能力凭据，任何人拿到即可控制这台远程 Orca，请勿外传）'
    return {
      ok: true,
      message,
      address,
      pairingUrl: parsed.pairingUrl,
      webClientUrl: parsed.webClientUrl,
      endpoint: parsed.endpoint,
      revokeHint: revokeHint()
    }
  }

  /**
   * 手机 / 网页连接预览：与 generatePairing 同一安全确认流程（由面板两步确认触发），
   * 明确这是 Orca runtime 配对（浏览器进入 Orca 原生 Web 客户端）；
   * 原生 Orca Mobile App 的配对/二维码走 Orca 自己的配对界面，不在此伪装生成。
   */
  async orcaConnectPreview(): Promise<OrcaConnectPreview> {
    const pairing = await this.generatePairing()
    const appHint =
      '这是 Orca runtime 访问入口：手机/电脑浏览器打开网页链接即可进入 Orca 原生 Web 客户端并控制这台远程 Orca。' +
      '原生 Orca Mobile App 请使用 Orca 自己的配对界面（或在已配对终端运行 orca pair --mobile）扫码；本插件不启动 HTTP 服务、不生成/不显示动态二维码、不外传凭据。'
    if (!pairing.ok) {
      return {
        ok: false,
        message: pairing.message,
        address: pairing.address,
        pairingUrl: '',
        webClientUrl: '',
        endpoint: '',
        scope: 'runtime',
        appHint,
        revokeHint: pairing.revokeHint || revokeHint()
      }
    }
    return {
      ok: true,
      message: pairing.message,
      address: pairing.address,
      pairingUrl: pairing.pairingUrl,
      webClientUrl: pairing.webClientUrl,
      endpoint: pairing.endpoint,
      scope: 'runtime',
      appHint,
      revokeHint: pairing.revokeHint
    }
  }

  /** 只读查看 Orca 原生已配对设备（按需调用本机 CLI；不落 storage / 快照 / 日志）。 */
  async orcaDevices(): Promise<OrcaDevicesOutput> {
    const empty: OrcaDevicesOutput = { ok: false, message: '', devices: [], revokeHint: revokeHint() }
    let result
    try {
      result = await this.deps.runPair(['devices', '--json'], { timeoutMs: 15000 })
    } catch {
      return { ...empty, message: '调用 orca pair devices 失败（无法启动 CLI 或超时）' }
    }
    if (result.code !== 0) {
      return { ...empty, message: `orca pair devices 退出码 ${result.code}（已隐藏 CLI 输出）` }
    }
    const parsed = parsePairDevicesOutput(result.stdout || result.stderr)
    if (!parsed.ok) return { ...empty, message: parsed.message }
    return {
      ok: true,
      message: parsed.devices.length ? `已读取 ${parsed.devices.length} 个已配对设备（仅展示，未存储）` : '当前没有已配对设备',
      devices: parsed.devices,
      revokeHint: revokeHint()
    }
  }

  // ── 旧 DSH 配置导入 / 遗留 npc 检测与停止 ──────────────────────────────────
  private async detectLegacyNpc(npcPid: number | null): Promise<LegacyNpcStatus> {
    const empty: LegacyNpcStatus = { present: false, pids: [], hint: '' }
    try {
      const processes = await this.deps.listProcesses()
      const self = this.deps.selfPid ? this.deps.selfPid() : process.pid
      const pids = findLegacyNpcPids(processes, [self, npcPid])
      if (!pids.length) return empty
      return { present: true, pids, hint: LEGACY_NPC_HINT }
    } catch {
      // 进程扫描失败不影响快照其余部分
      return empty
    }
  }

  /**
   * 从旧 DSH nps-manager 的 config.json 一键导入：
   * * vkey 经现有 saveVkey（校验 + 写加密 secrets），绝不回显、不进日志/普通 storage/返回值；
   * * 隧道以 enabled:false 导入，跳过 serverPort 已存在、id 已存在（含 orca-self）或字段非法的条目；
   * * 只在主人明确点击触发，不自动读取/导入。
   */
  async importLegacy(): Promise<LegacyImportOutput> {
    const settings = await this.settingsView()
    const configPath = (settings.legacyConfigPath || DEFAULT_LEGACY_CONFIG_PATH).trim() || DEFAULT_LEGACY_CONFIG_PATH
    const base: LegacyImportOutput = {
      ok: false,
      message: '',
      configPath,
      vkeySaved: false,
      imported: 0,
      skipped: 0,
      skippedInvalid: 0,
      importedTunnelIds: [],
      skippedTunnelIds: [],
      legacyNpsServer: '',
      legacyBridgePort: null,
      currentNpsDomain: settings.npsDomain,
      currentBridgePort: settings.bridgePort,
      domainMatches: true,
      bridgePortMatches: true
    }

    let text: string
    try {
      text = await this.deps.readLegacyConfig(configPath)
    } catch (error) {
      const code = (error as NodeJS.ErrnoException | undefined)?.code
      const reason = code === 'ENOENT' ? '文件不存在' : code ? `读取失败（${code}）` : '读取失败'
      return { ...base, message: `读取 DSH 配置失败：${reason}（${configPath}）` }
    }

    const parsed = parseLegacyConfigText(text, { validateVkey, normalizeDomain, parsePort })
    if (!parsed.ok) {
      return { ...base, message: parsed.message }
    }

    // 复用现有 saveVkey（校验 + 写入加密 secrets + 触发变更），不回显 vkey。
    const saved = await this.saveVkey(parsed.vkey)
    const vkeySaved = saved.ok

    const existing = await this.deps.readTunnels()
    const existingIds = new Set(existing.map((tunnel) => tunnel.id))
    const existingServerPorts = new Set(existing.map((tunnel) => tunnel.serverPort))
    const now = this.now()
    const added: TunnelRecord[] = []
    const importedTunnelIds: string[] = []
    const skippedTunnelIds: string[] = []
    for (const tunnel of parsed.tunnels) {
      // orca-self 保留给「一键暴露本机 Orca」；无论是否已存在都不让导入占用/覆盖它。
      if (
        tunnel.id === ORCA_TUNNEL_ID ||
        existingIds.has(tunnel.id) ||
        existingServerPorts.has(tunnel.serverPort)
      ) {
        skippedTunnelIds.push(tunnel.id)
        continue
      }
      existingIds.add(tunnel.id)
      existingServerPorts.add(tunnel.serverPort)
      added.push({
        id: tunnel.id,
        name: tunnel.name,
        localHost: tunnel.localHost,
        localPort: tunnel.localPort,
        serverPort: tunnel.serverPort,
        enabled: false,
        createdAt: now,
        updatedAt: now
      })
      importedTunnelIds.push(tunnel.id)
    }
    if (added.length) await this.deps.writeTunnels([...existing, ...added])
    this.changed()

    const currentDomain = normalizeDomain(settings.npsDomain)
    const domainMatches = !parsed.npsServer || (currentDomain.ok && currentDomain.host === parsed.npsServer)
    const bridgePortMatches = parsed.bridgePort === null || parsed.bridgePort === settings.bridgePort
    const notes: string[] = []
    notes.push(`已从 DSH 配置导入：新增 ${importedTunnelIds.length} 条隧道（默认停用），跳过 ${skippedTunnelIds.length} 条已存在/冲突条目`)
    if (parsed.skippedInvalid) notes.push(`另有 ${parsed.skippedInvalid} 条字段非法被跳过`)
    notes.push(vkeySaved ? 'vkey 已写入加密 secrets（不回显）' : `vkey 未保存：${saved.message}`)
    const serverHint = `${parsed.npsServer || '（未配置）'}:${parsed.bridgePort ?? '（未配置）'}`
    if (!domainMatches || !bridgePortMatches) {
      notes.push(`提示：DSH 配置里的服务端是 ${serverHint}，当前插件设置是 ${settings.npsDomain}:${settings.bridgePort}；请到「设置 → 插件 → Orca 远程控制中心」核对 npsDomain / bridgePort`)
    } else if (parsed.npsServer || parsed.bridgePort !== null) {
      notes.push(`服务端配置与当前设置一致（${settings.npsDomain}:${settings.bridgePort}）`)
    }
    if (importedTunnelIds.length) notes.push('导入的隧道默认停用，确认无误后再到隧道列表逐个启用')

    return {
      ...base,
      ok: vkeySaved,
      message: notes.join('；'),
      vkeySaved,
      imported: importedTunnelIds.length,
      skipped: skippedTunnelIds.length,
      skippedInvalid: parsed.skippedInvalid,
      importedTunnelIds,
      skippedTunnelIds,
      legacyNpsServer: parsed.npsServer,
      legacyBridgePort: parsed.bridgePort,
      domainMatches,
      bridgePortMatches
    }
  }

  /**
   * 停止检测到的 DSH 遗留 npc：重新扫描（不信任面板传来的 pid），只对命令行匹配
   * `nps-manager/bin/npc` 或 `dsh-control-npc.conf` 且不属于本插件的 pid 发 SIGTERM，
   * 超时仍存活才 SIGKILL。不碰本插件自己的 npc 或任何无关进程。
   */
  async stopLegacyNpc(): Promise<StopLegacyNpcOutput> {
    const npcStatus = this.npc.getStatus()
    let processes: ProcessInfo[]
    try {
      processes = await this.deps.listProcesses()
    } catch {
      return { ok: false, message: '扫描进程失败，未停止任何进程', stopped: [], remaining: [] }
    }
    const self = this.deps.selfPid ? this.deps.selfPid() : process.pid
    const pids = findLegacyNpcPids(processes, [self, npcStatus.pid])
    if (!pids.length) {
      return { ok: true, message: '没有检测到 DSH 遗留 npc，无需停止', stopped: [], remaining: [] }
    }
    const sleep = this.deps.sleep ?? ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)))
    const result = await stopLegacyProcesses(pids, {
      signalProcess: (pid, signal) => this.deps.signalProcess(pid, signal),
      isProcessAlive: (pid) => this.deps.isProcessAlive(pid),
      sleep,
      timeoutMs: this.deps.legacyKillTimeoutMs ?? 1500,
      pollMs: 50
    })
    this.changed()
    const message = result.remaining.length
      ? `已尝试停止 DSH 遗留 npc（pid ${result.stopped.join('、') || '无'}）；仍有进程未退出：${result.remaining.join('、')}`
      : `已停止 DSH 遗留 npc（pid ${result.stopped.join('、')}）`
    return { ok: result.remaining.length === 0, message, stopped: result.stopped, remaining: result.remaining }
  }

  // ── 诊断 ────────────────────────────────────────────────────────────────────
  async health(): Promise<RuntimeHealthOutput> {
    const settings = await this.settingsView()
    const status = this.npc.getStatus()
    const npcBinaryExists = settings.npcPath ? await this.deps.fileExists(settings.npcPath).catch(() => false) : false
    const localReachable = await this.deps.probePort('127.0.0.1', settings.orcaLocalPort).catch(() => false)
    return {
      ok: true,
      message: '',
      npc: {
        state: status.state,
        stateLabel: npcStateLabel(status.state),
        pid: status.pid,
        startedAt: status.startedAt,
        onlineAt: status.onlineAt,
        lastError: status.lastError,
        retries: status.retries,
        activeTunnelIds: status.activeTunnelIds,
        logs: status.lines.slice(-120)
      },
      localReachable,
      hasVkey: await this.hasVkey(),
      npcBinaryExists
    }
  }

  /** bridge 地址（诊断展示）。 */
  async bridgeAddress(): Promise<string> {
    const settings = await this.settingsView()
    return bridgeAddress(settings.npsDomain, settings.bridgePort)
  }
}

export function revokeHint(): string {
  return '关闭隧道 ≠ 撤销已有配对设备：拿到过链接的设备仍可连接。用 `orca pair devices` 查看已配对设备，`orca pair revoke <id>` 撤销。'
}
