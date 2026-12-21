// 面板 ↔ worker 的唯一契约：两边都 import 这个文件做声明合并。
//
// 约定：
// * 所有请求返回带 `ok` 的结构，业务错误走 `message`（人能读的中文），不把异常抛给面板。
// * worker 主动推送用 `orca.panels.post`，事件名以 `nps.` 开头。
// * vkey（客户端密钥）永远不出现在任何返回结构、日志或快照里：快照只给 `hasVkey` 布尔值。
// * 配对链接 / 网页链接含配对能力凭据：只在主人点「生成配对链接」时按需返回，不落 storage、
//   不写日志、不进快照。
export {}

/** 一条隧道（持久配置；不含任何凭据）。 */
export interface TunnelRecord {
  id: string
  name: string
  localHost: string
  localPort: number
  serverPort: number
  /** 是否希望随 npc 启动（false = 仅保存、不参与本次 npc 配置）。 */
  enabled: boolean
  createdAt: number
  updatedAt: number
}

/** 面板展示的隧道行：配置 + 运行时状态。 */
export interface TunnelRow extends TunnelRecord {
  /** 该隧道当前是否写进了运行中的 npc 配置。 */
  active: boolean
  /** 本地目标端口当前是否可达（诊断用）。 */
  localReachable: boolean
  /** 公网地址（域名:服务端端口），仅展示用。 */
  remoteAddress: string
}

export type NpcState = 'stopped' | 'starting' | 'online' | 'reconnecting' | 'failed'

export interface NpcStatus {
  state: NpcState
  stateLabel: string
  pid: number | null
  startedAt: number | null
  onlineAt: number | null
  lastError: string
  /** 本次运行累计重连次数（来自 npc 日志）。 */
  retries: number
  /** 运行中的配置里包含哪些 tunnel id。 */
  activeTunnelIds: string[]
  /** 最近日志（已脱敏；vkey 不会出现）。 */
  logs: string[]
}

export interface SettingsView {
  npsDomain: string
  bridgePort: number
  npcPath: string
  orcaLocalPort: number
  orcaBinary: string
  /** 旧 DSH nps-manager 的 config.json 路径（只在主人点击导入时读取）。 */
  legacyConfigPath: string
}

/** 检测到的 DSH 遗留 npc 进程（只读探测结果；不含任何凭据）。 */
export interface LegacyNpcStatus {
  present: boolean
  pids: number[]
  hint: string
}

/** 手机/网页连接凭据仅作短期预览：不落 storage、不进快照、不写日志。 */
export interface OrcaConnectPreview {
  ok: boolean
  message: string
  address: string
  pairingUrl: string
  webClientUrl: string
  endpoint: string
  scope: 'runtime'
  appHint: string
  revokeHint: string
}

export interface OrcaDeviceView {
  deviceId: string
  name: string
  scope: string
  pairedAt: number | null
  lastSeenAt: number | null
}

export interface OrcaDevicesOutput extends OkOutput {
  devices: OrcaDeviceView[]
  revokeHint: string
}

/** 用户主动保存的普通网页快捷入口；不保存任何能力凭据。 */
export interface ShortcutRecord {
  id: string
  title: string
  url: string
  description: string
  enabled: boolean
  order: number
  createdAt: number
  updatedAt: number
}

export interface ShortcutInput {
  id?: string
  title: string
  url: string
  description?: string
  enabled?: boolean
}

export interface ShortcutRow {
  id: string
  title: string
  description: string
  enabled: boolean
  order: number
  /** 仅展示域名（origin）；完整 URL 不进入自动快照。 */
  origin: string
}

export interface RuntimeCapabilityView {
  httpApiHost: boolean
  dynamicQrImage: boolean
  externalOpen: boolean
}

export interface Snapshot {
  hasVkey: boolean
  tunnels: TunnelRow[]
  npc: NpcStatus
  settings: SettingsView
  /** 一键暴露本机 Orca 的当前公网地址（由 orca-self 隧道推导，可能为空）。 */
  orcaRemoteAddress: string
  /** 本地 Orca 端口当前是否可达（诊断）。 */
  orcaLocalReachable: boolean
  /** DSH 遗留 npc 进程检测结果（用于提示并让主人手动停止）。 */
  legacyNpc: LegacyNpcStatus
  /** 普通快捷入口（不含任何配对能力凭据）。 */
  shortcuts: ShortcutRow[]
  /** 当前宿主能力边界，UI 据此提示，不伪装不存在的 HTTP/QR 能力。 */
  capabilities: RuntimeCapabilityView
  /** 最近的错误（整体性，人话）。 */
  error: string
  fetchedAt: number
}

export interface OkOutput {
  ok: boolean
  message: string
}

export interface SaveVkeyOutput extends OkOutput {
  hasVkey: boolean
}

export interface TunnelInput {
  id?: string
  name: string
  localHost?: string
  localPort: number
  serverPort: number
  enabled?: boolean
}

export interface DeleteTunnelInput {
  id: string
}

export interface ToggleTunnelInput {
  id: string
  enabled: boolean
}

export interface ExposeOrcaInput {
  /** 公网服务端端口；必须与 `orca pair --address` 用的端口一致。 */
  serverPort: number
  /** 可选：覆盖本机 Orca 端口，默认取设置 orcaLocalPort。 */
  localPort?: number
}

export interface ExposeOrcaOutput extends OkOutput {
  /** `域名:serverPort`，与配对用的 --address 一致。 */
  remoteAddress: string
  /** npc 是否确认上线。 */
  npcOnline: boolean
  /** 本地 Orca 端口是否可达。 */
  localReachable: boolean
}

export interface GeneratePairingOutput extends OkOutput {
  /** 传给 `orca pair --address` 的地址（域名:serverPort）。 */
  address: string
  /** `orca://pair?...` 配对链接（含能力凭据，仅本次返回）。 */
  pairingUrl: string
  /** 网页客户端链接（`.../web-index.html#pairing=...`，含能力凭据）。 */
  webClientUrl: string
  /** 配对链接里广告的 endpoint（如 ws://域名:端口）。 */
  endpoint: string
  /** 提醒：关闭隧道不等于撤销已配对设备。 */
  revokeHint: string
}

export interface LegacyImportOutput extends OkOutput {
  /** 本次读取的 DSH config.json 路径（不含内容）。 */
  configPath: string
  /** vkey 是否已写入插件加密 secrets（不回显）。 */
  vkeySaved: boolean
  /** 成功导入的隧道条数（均以 enabled:false 保存）。 */
  imported: number
  /** 因 serverPort / id 已存在（含 orca-self）而跳过的条数。 */
  skipped: number
  /** DSH 配置里字段非法而跳过的隧道条数。 */
  skippedInvalid: number
  importedTunnelIds: string[]
  skippedTunnelIds: string[]
  /** DSH 配置里的服务端地址 / 端口（供主人在设置里核对）。 */
  legacyNpsServer: string
  legacyBridgePort: number | null
  /** 当前插件设置里的值，以及是否与 DSH 配置一致。 */
  currentNpsDomain: string
  currentBridgePort: number
  domainMatches: boolean
  bridgePortMatches: boolean
}

export interface StopLegacyNpcOutput extends OkOutput {
  /** 已尝试停止（SIGTERM→超时 SIGKILL）的 DSH 遗留 npc pid。 */
  stopped: number[]
  /** 停止后仍检测到的 DSH 遗留 npc pid（可能无权限或未退出）。 */
  remaining: number[]
}

export interface RuntimeHealthOutput extends OkOutput {
  npc: NpcStatus
  localReachable: boolean
  hasVkey: boolean
  npcBinaryExists: boolean
}

declare module 'orca' {
  interface PluginRequests {
    /** 保存 vkey 到加密 secrets（仅存不回显）。 */
    'nps.saveVkey': { input: { vkey: string }; output: SaveVkeyOutput }
    'nps.clearVkey': { output: SaveVkeyOutput }
    /** 读取快照（配置 + 隧道 + npc 状态 + 诊断）。 */
    'nps.snapshot': { input: { probe?: boolean }; output: Snapshot }
    /** 新增或修改隧道（serverPort 冲突会被拦截）。 */
    'nps.saveTunnel': { input: TunnelInput; output: OkOutput }
    'nps.deleteTunnel': { input: DeleteTunnelInput; output: OkOutput }
    'nps.toggleTunnel': { input: ToggleTunnelInput; output: OkOutput }
    /** 按当前启用隧道启动 / 重启 npc。 */
    'nps.startNpc': { output: OkOutput }
    'nps.stopNpc': { output: OkOutput }
    /** 一键暴露本机 Orca：确保 orca-self 隧道并启动 npc。 */
    'nps.exposeOrca': { input: ExposeOrcaInput; output: ExposeOrcaOutput }
    /** 生成配对链接（仅用户主动点击时调用；不落盘、不写日志）。 */
    'nps.generatePairing': { output: GeneratePairingOutput }
    /** 手机/网页连接预览：与 generatePairing 同一安全确认流程，明确是 runtime scope。 */
    'nps.orcaConnectPreview': { output: OrcaConnectPreview }
    /** 查看 Orca 原生配对设备（只读元数据；不落 storage/快照）。 */
    'nps.orcaDevices': { output: OrcaDevicesOutput }
    /** 普通快捷入口 CRUD（拒绝凭据 URL；不存完整 URL 于快照）。 */
    'nps.saveShortcut': { input: ShortcutInput; output: OkOutput }
    'nps.deleteShortcut': { input: { id: string }; output: OkOutput }
    'nps.toggleShortcut': { input: { id: string; enabled: boolean }; output: OkOutput }
    'nps.moveShortcut': { input: { id: string; direction: 'up' | 'down' }; output: OkOutput }
    /** 仅用用户手势打开已保存的快捷入口：按需取回 URL，由面板 shell.openExternal 打开；forEdit 供编辑已停用入口。 */
    'nps.getShortcutUrl': { input: { id: string; forEdit?: boolean }; output: { ok: boolean; message: string; url: string } }
    /** 从旧 DSH nps-manager 配置导入 vkey 与隧道（只在主人明确点击时调用；vkey 不回显）。 */
    'nps.importLegacy': { output: LegacyImportOutput }
    /** 停止检测到的 DSH 遗留 npc（只对命令行匹配的 pid 发 SIGTERM→SIGKILL）。 */
    'nps.stopLegacyNpc': { output: StopLegacyNpcOutput }
    /** 诊断：本地端口可达性、npc 二进制是否存在、npc 运行状态。 */
    'nps.health': { output: RuntimeHealthOutput }
  }
  interface PluginPanelEvents {
    'nps.snapshot': Snapshot
  }
}
