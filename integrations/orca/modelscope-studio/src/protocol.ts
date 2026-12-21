// 面板 ↔ worker 的唯一契约：两边都 import 这个文件做声明合并。
//
// 约定：
// * 所有请求都返回带 `ok` 的结构，业务错误走 `message`，不把异常抛给面板——
//   面板拿到的是「人能读的中文原因」，而不是 host 的 `action_failed`。
// * worker 主动推送用 `orca.panels.post`，事件名以 `studio.` 开头。
// * 访问令牌（ModelScope）与创空间网关令牌都不出现在返回结构里（脱敏后才给面板）。
export {}

export type TemplateId = 'orca' | 'ttyd' | 'both'

export type Visibility = 'protected' | 'public' | 'private'

/** 卡片按钮分支（与 modelscope.statusCategory 同口径）：决定主按钮与 deploy 文案。 */
export type StatusCategory = 'running' | 'sleeping' | 'in_flight' | 'failed' | 'other'

/** worker 里跑着的一次异步动作（部署 / 写令牌 / 唤醒），面板据此显示进度。 */
export type StudioJobKind = 'deploy' | 'secrets' | 'wake' | 'stop' | 'redeploy'

export interface StudioJob {
  owner: string
  repoName: string
  kind: StudioJobKind
  startedAt: number
  /** 正在做的那一步（中文，直接展示）。 */
  step: string
}

export interface StudioRow {
  owner: string
  name: string
  displayName: string
  /** runtime.status 原值，见 StudioStatus。 */
  status: string
  statusLabel: string
  /** 卡片按钮按这个分支自适应（running / sleeping / in_flight / failed / other）。 */
  category: StatusCategory
  /** 当前实际运行配置的硬件（可能为空）。 */
  hardware: string
  /** 访问地址（无 scheme 的 host，或完整 URL）。 */
  host: string
  visibility: string
  sdkType: string
  lastModified: string
  errorMessage: string
  /** 是不是本插件建的（名称以 orca- 开头，或存在 ORCA_GATEWAY_TOKEN 密文）。 */
  managed: boolean
  template: TemplateId | null
  hasGatewayToken: boolean
  /** 最近一次取到的配对链接（orca / both 模板，来自运行日志）；没有为空串。 */
  pairingCode: string
  /** 正在跑的动作，没有就是 null。 */
  job: StudioJob | null
  /** 最近一次救活尝试的结果（人话，可为空）。 */
  note: string
}

export interface StudioTemplateOption {
  id: TemplateId
  name: string
  summary: string
  /** 容器细节，展示给主人确认（端口、进程、鉴权方式）。 */
  details: string[]
}

export interface HardwareOption {
  name: string
  label: string
  free: boolean
  supported: boolean
}

export interface LogEntry {
  /** 平台日志本身没有可靠时间戳，这里用拉取顺序 + 序号。 */
  seq: number
  text: string
}

export interface AccountState {
  /** 是否已保存访问令牌。 */
  hasToken: boolean
  owner: string
  nickname: string
  /** 云端状态探测失败时的原因（令牌失效等）。 */
  error: string
}

export interface PluginSettingsView {
  refreshIntervalSec: number
  autoWake: boolean
  wakeCooldownSec: number
  allowPublic: boolean
  defaultTemplate: TemplateId
  defaultVisibility: Visibility
  orcaRuntimeUrl: string
  orcaRuntimeVersion: string
  orcaRuntimeSha256: string
  ttydUrl: string
}

export interface Snapshot {
  account: AccountState
  studios: StudioRow[]
  settings: PluginSettingsView
  templates: StudioTemplateOption[]
  /** 拉取失败的整体错误（列表为空时显示）。 */
  error: string
  fetchedAt: number
}

export interface CreateStudioInput {
  template: TemplateId
  /** 为空时 worker 以 orca-<template>-<时间/随机> 生成。 */
  repoName?: string
  displayName?: string
  hardware?: string
  visibility?: Visibility
}

export interface AccessInfo {
  owner: string
  name: string
  /** 体验页地址（带 /#token=…，打开即落 Cookie）。 */
  url: string
  /** 不带令牌的裸地址。 */
  baseUrl: string
  /** 远端 Orca（orcad）经网关的地址：单模板 orca 是裸地址，both 是 `https://<host>/orca`。 */
  orcaUrl: string
  /** 网关令牌（明文，只在主人主动查看时返回）。 */
  token: string
  template: TemplateId | null
  /** 远端 Orca 的配对链接；模板 ttyd 为 null。 */
  pairingCode: string | null
  pairingHint: string
  /** 令牌来源：创空间密文 / 本地账本恢复。 */
  tokenSource: string
  /** 模板 B 的 ttyd 登录密码（明文给面板，方便直接登录；模板 A 恒为空）。 */
  ttydPassword: string
}

export interface StudioActionInput {
  owner: string
  name: string
  /** 当前状态（可选）：deploy 用它区分「唤醒 / 重新部署」的文案。 */
  status?: string
}

export interface LogsInput extends StudioActionInput {
  kind: 'build' | 'run' | 'all'
  pageSize?: number
}

export interface StudioLogsOutput {
  ok: boolean
  message: string
  entries: LogEntry[]
}

export interface OkOutput {
  ok: boolean
  message: string
}

export interface CreateStudioOutput extends OkOutput {
  owner: string
  name: string
}

declare module 'orca' {
  interface PluginRequests {
    /** 账号页：保存 / 校验 ModelScope 访问令牌并解析 owner。 */
    'studio.saveToken': { input: { token: string }; output: AccountState & { ok: boolean; message: string } }
    'studio.clearToken': { output: OkOutput }
    /** 读一次快照：账号 + 创空间列表；refresh 时还会顺带救活休眠的托管创空间。 */
    'studio.snapshot': { input: { refresh?: boolean }; output: Snapshot }
    /** 可用硬件档位（匿名可读，选了令牌时带上以获得账号可见的档位）。 */
    'studio.hardware': { output: { options: HardwareOption[]; message: string } }
    /** 新建 + 一键部署。 */
    'studio.create': { input: CreateStudioInput; output: CreateStudioOutput }
    'studio.deploy': { input: StudioActionInput; output: OkOutput }
    'studio.stop': { input: StudioActionInput; output: OkOutput }
    /** 重新写一次网关令牌（会轮换）并重新部署。 */
    'studio.rotateToken': { input: StudioActionInput; output: AccessInfo & { ok: boolean; message: string } }
    'studio.logs': { input: LogsInput; output: StudioLogsOutput }
    /** 查看访问地址 + 令牌（模板 A 另含配对链接）。 */
    'studio.access': { input: StudioActionInput; output: AccessInfo & { ok: boolean; message: string } }
    /** 把访问地址在默认浏览器里打开（面板用，需要点击手势）。 */
    'studio.settings': { output: PluginSettingsView }
  }
  interface PluginPanelEvents {
    /** 快照变化（列表、状态、任务进度）；面板据此重绘。 */
    'studio.snapshot': Snapshot
  }
}
