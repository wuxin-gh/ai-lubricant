// 插件的业务核心：账号 → 列表 → 新建并部署 → 唤醒/停止 → 令牌/访问信息。
//
// 与本地文件、时间等「副作用」全部通过 `StudioDeps` 注入，测试可以完全离线跑
// （见 src/service.test.ts）；worker 只负责把 `orca` 对象接到这里的实现上。
//
// 本地账本（plugin storage，键见 STORAGE_*）记两件 API 拿不回来的事：
//   * 网关令牌：创空间密文写入后 value 永不再返回，只能本地留底；
//   * 模板、ttyd 密码、最近一次配对链接 / 救活记录。
import {
  ModelScopeError,
  IN_FLIGHT_STATES,
  SLEEPING_STATES,
  createStudio,
  deploy,
  getLogs,
  getStudio,
  listHardware,
  listSecretKeys,
  listStudios,
  publicUrl,
  setSecret,
  statusCategory,
  statusLabel,
  stop as stopStudio,
  whoami,
  type HardwareItem,
  type HttpFn,
  type StudioSummary
} from './modelscope'
import {
  TEMPLATES,
  TTYD_PASSWORD_ENV,
  TTYD_USER,
  TOKEN_ENV,
  newRepoName,
  newToken,
  plainVariables,
  renderArtifacts,
  type RenderOptions,
  type TemplateId
} from './templates'
import { StudioPushError, pushFiles, type GitRunner } from './gitpush'
import type {
  AccessInfo,
  AccountState,
  CreateStudioInput,
  CreateStudioOutput,
  HardwareOption,
  LogEntry,
  LogsInput,
  OkOutput,
  PluginSettingsView,
  Snapshot,
  StudioActionInput,
  StudioJob,
  StudioLogsOutput,
  StudioRow,
  Visibility
} from './protocol'

export const STORAGE_ACCOUNT = 'account'
export const STORAGE_STUDIOS = 'studios'
export const STORAGE_LOGS = 'logs'

export const MS_TOKEN_SECRET = 'modelscope-access-token'

export const DEFAULT_SETTINGS: PluginSettingsView = {
  refreshIntervalSec: 60,
  autoWake: true,
  wakeCooldownSec: 600,
  allowPublic: false,
  defaultTemplate: 'both',
  defaultVisibility: 'protected',
  orcaRuntimeUrl: '',
  orcaRuntimeVersion: '',
  orcaRuntimeSha256: '',
  ttydUrl: ''
}

// ── 本地账本结构 ────────────────────────────────────────────────────────────
export interface AccountRecord {
  owner: string
  nickname: string
  savedAt: number
}

/** 每个创空间一条：插件自己知道的、API 不会返回的东西。 */
export interface StudioRecord {
  template: TemplateId | null
  gatewayToken: string
  ttydPassword: string
  pairingCode: string
  pairingUpdatedAt: number
  note: string
  lastWakeAt: number
  updatedAt: number
}

export type StudioBook = Record<string, StudioRecord>

export interface LogRecord {
  seq: number
  text: string
  at: number
}

export type LogBook = Record<string, LogRecord[]>

export function studioKey(owner: string, name: string): string {
  return `${owner}/${name}`
}

/** 账本里「键在」就等于「本插件写过它」（令牌留底、模板等）；空壳记录不算。 */
export function isManagedRecord(record: StudioRecord | undefined): boolean {
  return Boolean(record && (record.template || record.gatewayToken || record.ttydPassword || record.updatedAt))
}

export function emptyRecord(template: TemplateId | null = null): StudioRecord {
  return {
    template,
    gatewayToken: '',
    ttydPassword: '',
    pairingCode: '',
    pairingUpdatedAt: 0,
    note: '',
    lastWakeAt: 0,
    updatedAt: 0
  }
}

// ── 注入点 ──────────────────────────────────────────────────────────────────
export interface SecretStore {
  get(key: string): Promise<string | null>
  set(key: string, value: string): Promise<void>
  delete(key: string): Promise<void>
}

export interface StudioDeps {
  http: HttpFn
  /** 从插件加密 secrets 读 ModelScope 令牌；没存返回空串。 */
  getMsToken(): Promise<string>
  setMsToken(token: string): Promise<void>
  /** 创空间密文：测试里换成内存实现。 */
  secrets: SecretStore
  /** 插件 storage 的两把账本。 */
  readAccount(): Promise<AccountRecord | null>
  writeAccount(record: AccountRecord | null): Promise<void>
  readBook(): Promise<StudioBook>
  writeBook(book: StudioBook): Promise<void>
  readLogs(): Promise<LogBook>
  writeLogs(logs: LogBook): Promise<void>
  /** 插件设置（刷新间隔 / 自动唤醒 / 发行包地址等）。 */
  getSettings(): Promise<PluginSettingsView>
  /** 渲染参数（设置里的发行包地址等）。 */
  renderOptions(): Promise<RenderOptions>
  /** 是否允许把 visibility 设为 public。 */
  allowPublic(): Promise<boolean>
  push?: GitRunner
  now?: () => number
  randomSuffix?: () => string
  /** 轮询 runtime.status 的间隔与总超时（测试里调小）。 */
  pollIntervalMs?: number
  pollTimeoutMs?: number
  /** 每次快照变化时通知（worker 用它 post 给面板）。 */
  onChange?: () => void
  log?: (message: string) => void
}

function suffix(): string {
  const bytes = new Uint8Array(4)
  globalThis.crypto.getRandomValues(bytes)
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
}

function messageOf(error: unknown): string {
  if (error instanceof ModelScopeError) return error.message
  if (error instanceof StudioPushError) return `推送仓库失败：${error.message}`
  if (error instanceof Error) return error.message
  return String(error)
}

/** 把一台创空间归一成面板行。`managed` = 账本里有它的记录（isManagedRecord），不按名字猜。 */
export function toRow(
  studio: StudioSummary,
  record: StudioRecord | undefined,
  job: StudioJob | null
): StudioRow {
  const hasGatewayToken = Boolean(record?.gatewayToken)
  const managed = isManagedRecord(record)
  return {
    owner: studio.owner,
    name: studio.repoName,
    displayName: studio.displayName,
    status: studio.status,
    statusLabel: statusLabel(studio.status),
    category: statusCategory(studio.status),
    hardware: studio.hardware,
    host: studio.host,
    visibility: studio.visibility,
    sdkType: studio.sdkType,
    lastModified: studio.lastModified,
    errorMessage: studio.errorMessage,
    managed,
    template:
      record?.template ??
      (studio.repoName.startsWith('orca-both-')
        ? 'both'
        : studio.repoName.startsWith('orca-ttyd-')
          ? 'ttyd'
          : studio.repoName.startsWith('orca-orca-')
            ? 'orca'
            : null),
    hasGatewayToken,
    pairingCode: record?.pairingCode ?? '',
    job,
    note: record?.note ?? ''
  }
}

export function accessUrl(host: string, token: string): string {
  const base = publicUrl(host)
  if (!base) return ''
  return token ? `${base}/?token=${encodeURIComponent(token)}` : base
}

/** 远端 Orca（orcad）经网关的访问地址：both 模式下挂在 `/orca` 子路径。 */
export function orcaUrl(host: string, template: TemplateId | null): string {
  const base = publicUrl(host)
  if (!base) return ''
  return template === 'both' ? `${base}/orca` : base
}

/** 从 orcad 输出里找配对链接（它打印 `orca://pair?...`）。 */
export function findPairingCode(text: string): string | null {
  const match = /orca:\/\/pair\?[^\s"'<>]+/.exec(text || '')
  return match ? match[0] : null
}

/**
 * 远端 Orca 的接入提示。orcad 启动时会把 `Pairing URL: orca://pair?...` 打进运行日志（容器里没有
 * 浏览器终端，发行包不带 web client），所以引导主人去「日志 → 运行」里取，而不是让他在网页终端里敲命令。
 * both 模板同样适用（orcad 挂在 /orca 子路径，配对链接里的 endpoint 是 wss://<域名>/orca）。
 */
export function pairingHint(running: boolean, status: string): string {
  if (running) {
    return `在面板「日志 → 运行」的运行日志里找 orcad 打印的“Pairing URL: orca://pair?...”，复制整条链接，在本机执行：orca environment add --name studio --pairing-code '<链接>'。`
  }
  return `容器当前「${statusLabel(status)}」：先点「唤醒」，等状态变成运行中，运行日志里会出现 orca://pair?... 配对链接。`
}

export class StudioService {
  private deps: StudioDeps
  private jobs = new Map<string, StudioJob>()
  private deploying = new Set<string>()
  private snapshotCache: Snapshot | null = null

  constructor(deps: StudioDeps) {
    this.deps = deps
  }

  private now(): number {
    return this.deps.now ? this.deps.now() : Date.now()
  }

  private changed(): void {
    this.snapshotCache = null
    try {
      this.deps.onChange?.()
    } catch {
      // 通知失败不影响业务
    }
  }

  /** 当前 ModelScope 令牌；没存时抛 ModelScopeError（消息面向人）。 */
  async token(): Promise<string> {
    const token = (await this.deps.getMsToken()).trim()
    if (!token) throw new ModelScopeError('还没有保存 ModelScope 访问令牌。请先在面板顶部粘贴「个人中心 → 访问令牌」里的令牌。')
    return token
  }

  // ── 账号 ──────────────────────────────────────────────────────────────────
  async saveToken(rawToken: string): Promise<AccountState & { ok: boolean; message: string }> {
    const token = (rawToken || '').trim()
    if (!token) {
      return { ...(await this.accountState()), ok: false, message: '令牌为空' }
    }
    try {
      const me = await whoami(this.deps.http, token)
      await this.deps.setMsToken(token)
      const record: AccountRecord = { owner: me.username, nickname: me.nickname, savedAt: this.now() }
      await this.deps.writeAccount(record)
      this.changed()
      return {
        hasToken: true,
        owner: me.username,
        nickname: me.nickname,
        error: '',
        ok: true,
        message: `已验证并保存：${me.nickname || me.username}（owner=${me.username}）`
      }
    } catch (error) {
      return { ...(await this.accountState()), ok: false, message: messageOf(error) }
    }
  }

  async clearToken(): Promise<OkOutput> {
    await this.deps.setMsToken('')
    await this.deps.writeAccount(null)
    this.changed()
    return { ok: true, message: '已清除访问令牌' }
  }

  private async accountState(): Promise<AccountState> {
    const token = (await this.deps.getMsToken()).trim()
    if (!token) return { hasToken: false, owner: '', nickname: '', error: '' }
    const record = await this.deps.readAccount()
    // 有本地账号记录就不为了刷新列表再打一次 /users/me；列表调用失败时再回来诊断。
    return { hasToken: true, owner: record?.owner ?? '', nickname: record?.nickname ?? '', error: '' }
  }

  // ── 设置与模板 ────────────────────────────────────────────────────────────
  async settingsView(): Promise<PluginSettingsView> {
    return this.deps.getSettings()
  }

  templates() {
    return TEMPLATES
  }

  async hardware(): Promise<{ options: HardwareOption[]; message: string }> {
    try {
      const token = (await this.deps.getMsToken()).trim()
      const items: HardwareItem[] = await listHardware(this.deps.http, token)
      return {
        message: '',
        options: items.map((item) => ({
          name: item.name,
          label: `${item.specLabel}${item.resourceType === 'paid' ? '（付费）' : ''}${item.supported ? '' : ' · 不支持 Docker'}`,
          free: item.free,
          supported: item.supported
        }))
      }
    } catch (error) {
      return { options: [], message: messageOf(error) }
    }
  }

  // ── 快照与救活 ────────────────────────────────────────────────────────────
  async snapshot(options: { refresh?: boolean } = {}): Promise<Snapshot> {
    if (!options.refresh && this.snapshotCache) return this.snapshotCache
    const account = await this.accountState()
    const base: Snapshot = {
      account,
      studios: [],
      settings: await this.settingsView(),
      templates: this.templates(),
      error: '',
      fetchedAt: this.now()
    }
    if (!account.hasToken) {
      this.snapshotCache = base
      return base
    }
    let token = ''
    try {
      token = await this.token()
      if (!account.owner) {
        const me = await whoami(this.deps.http, token)
        const record: AccountRecord = { owner: me.username, nickname: me.nickname, savedAt: this.now() }
        await this.deps.writeAccount(record)
        base.account = { hasToken: true, owner: me.username, nickname: me.nickname, error: '' }
      }
      const studios = await listStudios(this.deps.http, token, base.account.owner)
      let book = await this.deps.readBook()
      if (options.refresh) await this.keepAlive(studios, token)
      // 列表里每 60s 顺手给运行中的远端 Orca 从运行日志抓配对链接，卡片上就能直接复制；
      // 抓日志失败静默（不影响列表），存量链接仍显示。
      book = await this.refreshVisiblePairingCodes(studios, book, token)
      base.studios = studios.map((studio) =>
        toRow(studio, book[studioKey(studio.owner, studio.repoName)], this.jobs.get(studioKey(studio.owner, studio.repoName)) ?? null)
      )
    } catch (error) {
      const message = messageOf(error)
      base.error = message
      base.account.error = message
    }
    this.snapshotCache = base
    return base
  }

  /** 运行中远端 Orca 的配对链接直接从运行日志取（卡片展示/复制用）。 */
  private async refreshVisiblePairingCodes(studios: StudioSummary[], book: StudioBook, token: string): Promise<StudioBook> {
    let changed = false
    for (const studio of studios) {
      if (studio.status !== 'Running') continue
      const key = studioKey(studio.owner, studio.repoName)
      const record = book[key]
      if (!record || (record.template !== 'orca' && record.template !== 'both')) continue
      const pairing = await this.refreshPairing(studio, record, token)
      if (pairing.patch.pairingCode) {
        book[key] = { ...record, ...pairing.patch, updatedAt: this.now() }
        changed = true
      }
    }
    if (changed) await this.deps.writeBook(book)
    return book
  }

  /**
   * 休眠/停止的托管创空间顺手唤醒（deploy 可重复调），但：
   * * 只碰本插件建的（isManagedRecord）——不擅自动主人的其它创空间；
   * * 冷却（设置项，默认 600s）避免「刚 deploy 完还在启动」时再打一次；
   * * 构建/部署中的不叠加动作；设置里关掉「自动唤醒」就什么都不做。
   */
  async keepAlive(studios: StudioSummary[], token: string): Promise<string[]> {
    const settings = await this.deps.getSettings()
    if (!settings.autoWake) return []
    const book = await this.deps.readBook()
    const cooldownMs = Math.max(60, settings.wakeCooldownSec) * 1000
    const woken: string[] = []
    for (const studio of studios) {
      const key = studioKey(studio.owner, studio.repoName)
      const record = book[key]
      if (!isManagedRecord(record)) continue
      if (IN_FLIGHT_STATES.has(studio.status) || !SLEEPING_STATES.has(studio.status)) continue
      if (this.now() - record.lastWakeAt < cooldownMs) continue
      try {
        await deploy(this.deps.http, token, studio.owner, studio.repoName)
        book[key] = { ...record, lastWakeAt: this.now(), note: `已唤醒（原状态 ${statusLabel(studio.status)}），等待容器启动`, updatedAt: this.now() }
        studio.status = 'Deploying'
        woken.push(key)
        this.deps.log?.(`[studio] woke ${key}`)
      } catch (error) {
        book[key] = { ...record, lastWakeAt: this.now(), note: `唤醒失败：${messageOf(error)}`, updatedAt: this.now() }
      }
    }
    if (woken.length) {
      await this.deps.writeBook(book)
      this.snapshotCache = null
    }
    return woken
  }

  // ── 生命周期动作 ──────────────────────────────────────────────────────────
  async deployNow(input: StudioActionInput): Promise<OkOutput> {
    const key = studioKey(input.owner, input.name)
    try {
      const token = await this.token()
      // 本插件建的空间：重新部署时先把最新的渲染工件同步回仓库，否则模板 / Dockerfile 的修复永远到不了
      // 已经建好的空间（它只会拿仓库里的旧文件重建）。同步失败不阻断 deploy（例如仓库被手工改过），
      // 但要如实告诉主人「本次是按仓库现有文件重建」。
      const book = await this.deps.readBook()
      const record = book[key]
      // 文案按当前状态区分：休眠/停止叫「唤醒」，运行中/失败叫「重新部署」（底层都是同一个 deploy）。
      // 状态由面板带上（行里的 status）；没带时按「重新部署」处理，不做多余的详情探测。
      const verb = input.status && statusCategory(input.status) === 'sleeping' ? '唤醒' : '重新部署'
      let syncNote = `已触发${verb}`
      if (isManagedRecord(record) && record.template) {
        try {
          const files = renderArtifacts(record.template, await this.deps.renderOptions())
          const { pushed } = await pushFiles({ owner: input.owner, repo: input.name, token, files, runGit: this.deps.push })
          syncNote = pushed ? `已推送最新工件并${verb}` : `工件已是最新并${verb}`
        } catch (error) {
          syncNote = `已${verb}（未重新同步工件：${messageOf(error)}；本次按仓库现有文件重建）`
        }
      }
      await deploy(this.deps.http, token, input.owner, input.name)
      book[key] = { ...(book[key] ?? emptyRecord()), note: syncNote, updatedAt: this.now() }
      await this.deps.writeBook(book)
      this.changed()
      return { ok: true, message: `${syncNote}：${key}（构建需要几分钟，面板会自动刷新状态）` }
    } catch (error) {
      return { ok: false, message: messageOf(error) }
    }
  }

  async stopNow(input: StudioActionInput): Promise<OkOutput> {
    const key = studioKey(input.owner, input.name)
    try {
      const token = await this.token()
      await stopStudio(this.deps.http, token, input.owner, input.name)
      const book = await this.deps.readBook()
      const record = book[key] ?? emptyRecord()
      book[key] = { ...record, note: '已停止（释放算力），下次唤醒需重新部署', updatedAt: this.now() }
      await this.deps.writeBook(book)
      this.changed()
      return { ok: true, message: `已停止 ${key}` }
    } catch (error) {
      return { ok: false, message: messageOf(error) }
    }
  }

  // ── 新建 + 一键部署 ───────────────────────────────────────────────────────
  /**
   * 创建并触发部署，**不等容器就绪就返回**。
   *
   * 为什么要拆两步：面板的 `plugin.request` 上限 120 秒，而创空间构建要几分钟——在一次请求里
   * 等 Running 必然超时。所以这里只做到「触发部署」，返回后由 :meth:`waitForDeployed` 在后台
   * 轮询，面板照常按设置间隔刷新，状态自然就上去了。
   */
  async createAndDeploy(input: CreateStudioInput): Promise<CreateStudioOutput> {
    const template: TemplateId = input.template === 'ttyd' || input.template === 'both' ? input.template : 'orca'
    const visibility: Visibility = input.visibility ?? 'protected'
    if (visibility === 'public' && !(await this.deps.allowPublic())) {
      return { ok: false, message: '创建 public 创空间需要在插件设置里打开「允许公开代码」——public 会把仓库代码也公开。', owner: '', name: '' }
    }
    let owner = ''
    let name = ''
    let token = ''
    const keyRef = () => studioKey(owner, name)
    try {
      token = await this.token()
      const me = await whoami(this.deps.http, token)
      owner = me.username
      name = (input.repoName || '').trim() || newRepoName(template, (this.deps.randomSuffix ?? suffix)())
      if (!/^[a-z0-9][a-z0-9._-]{1,63}$/i.test(name)) {
        return { ok: false, message: '创空间名称只能用字母、数字、点、短横线、下划线（2–64 位）', owner, name }
      }
      const key = keyRef()
      const job: StudioJob = { owner, repoName: name, kind: 'deploy', startedAt: this.now(), step: '创建创空间' }
      this.jobs.set(key, job)
      this.changed()

      // 1) create studio（Docker 类型、protected：体验页对外、代码不公开）
      await createStudio(this.deps.http, token, {
        owner,
        repoName: name,
        displayName: input.displayName || name,
        description: '由 Orca 插件 modelscope-studio 托管：网关鉴权 + 随机令牌',
        visibility,
        hardware: input.hardware
      })

      // 2) 生成令牌（创空间密文写入后永不再返回，先本地留底）
      const gatewayToken = newToken(32)
      const usesTtyd = template === 'ttyd' || template === 'both'
      const ttydPassword = usesTtyd ? newToken(16) : ''
      const book = await this.deps.readBook()
      book[key] = { ...emptyRecord(template), gatewayToken, ttydPassword, updatedAt: this.now() }
      await this.deps.writeBook(book)

      // 3) 渲染工件并 git push
      job.step = '推送 Dockerfile / 网关到创空间仓库'
      this.changed()
      const files = renderArtifacts(template, await this.deps.renderOptions())
      // 先在本地过了参数校验再写密文——推送失败时密文已写也无害（下次部署会覆盖同名值）。
      await pushFiles({ owner, repo: name, token, files, runGit: this.deps.push })

      // 4) 写密文变量（令牌只走 secrets；variables 的值对能访问创空间的人可读）
      job.step = '写入网关令牌（创空间密文变量）'
      this.changed()
      await setSecret(this.deps.http, token, owner, name, TOKEN_ENV, gatewayToken, 'Orca 创空间网关令牌（插件生成）')
      if (usesTtyd) {
        await setSecret(this.deps.http, token, owner, name, TTYD_PASSWORD_ENV, ttydPassword, 'ttyd 网页终端登录密码（插件生成）')
      }
      // 5) 明文变量：只放非秘密（对外域名给 orcad 当 --pairing-address）
      const studio = await getStudio(this.deps.http, token, owner, name)
      const host = studio.host
      const settings = await this.deps.getSettings()
      const plain = {
        ...plainVariables(settings.orcaRuntimeVersion),
        ...(host ? { ORCA_PUBLIC_HOST: host } : {})
      }
      await setVariablesPlain(this.deps.http, token, owner, name, plain)

      // 6) 触发部署，之后后台等 Running（见 waitForDeployed）
      job.kind = 'deploy'
      job.step = '触发部署'
      this.changed()
      await deploy(this.deps.http, token, owner, name)
      this.jobs.delete(key)
      this.changed()
      return { ok: true, owner, name, message: `创空间 ${key} 已创建并触发部署，正在后台等容器就绪（状态会自动刷新）。` }
    } catch (error) {
      if (owner && name) {
        const book = await this.deps.readBook().catch(() => ({} as StudioBook))
        const key = studioKey(owner, name)
        const record = book[key] ?? emptyRecord(template)
        book[key] = { ...record, note: `部署失败：${messageOf(error)}`, updatedAt: this.now() }
        await this.deps.writeBook(book).catch(() => {})
        this.jobs.delete(key)
      }
      return { ok: false, owner, name, message: messageOf(error) }
    } finally {
      this.changed()
    }
  }

  /**
   * 后台等容器到 Running。谁调用都行（worker 在 create 之后启动），但每个 key 只跑一次：
   * 用 ``deploying`` 集合标记，避免面板重复触发把同一个创空间叠两次构建。
   */
  async waitForDeployed(owner: string, name: string, token: string): Promise<{ status: string; errorMessage: string }> {
    const key = studioKey(owner, name)
    const template: TemplateId | null = (await this.deps.readBook())[key]?.template ?? null
    if (this.deploying.has(key)) return { status: '', errorMessage: '' }
    this.deploying.add(key)
    try {
      const final = await this.waitForRunning(owner, name, token, (status) => {
        const job: StudioJob = { owner, repoName: name, kind: 'deploy', startedAt: this.now(), step: `等待容器就绪（${statusLabel(status)}）` }
        this.jobs.set(key, job)
        this.changed()
      })
      const book = await this.deps.readBook()
      const record = book[key] ?? emptyRecord(template)
      book[key] = {
        ...record,
        note:
          final.status === 'Running'
            ? '部署完成，容器运行中'
            : `部署未在时限内到 Running，当前 ${statusLabel(final.status)}${final.errorMessage ? `：${final.errorMessage}` : ''}`,
        lastWakeAt: this.now(),
        updatedAt: this.now()
      }
      await this.deps.writeBook(book)
      this.jobs.delete(key)
      this.changed()
      return { status: final.status, errorMessage: final.errorMessage }
    } finally {
      this.deploying.delete(key)
    }
  }

  /** 轮询 runtime.status 直到 Running / 失败 / 超时。 */
  async waitForRunning(
    owner: string,
    name: string,
    token: string,
    onStatus: (status: string) => void,
    timeoutMs = this.deps.pollTimeoutMs ?? 12 * 60_000,
    intervalMs = this.deps.pollIntervalMs ?? 10_000
  ): Promise<StudioSummary> {
    const deadline = this.now() + timeoutMs
    let last = await getStudio(this.deps.http, token, owner, name)
    onStatus(last.status)
    while (this.now() < deadline) {
      if (last.status === 'Running') return last
      if (last.status === 'BuildFailed' || last.status === 'DeployFailed') return last
      await new Promise((resolve) => setTimeout(resolve, intervalMs))
      last = await getStudio(this.deps.http, token, owner, name)
      onStatus(last.status)
    }
    return last
  }

  // ── 访问信息 / 令牌 ───────────────────────────────────────────────────────
  async access(input: StudioActionInput): Promise<AccessInfo & { ok: boolean; message: string }> {
    const key = studioKey(input.owner, input.name)
    try {
      const token = await this.token()
      const studio = await getStudio(this.deps.http, token, input.owner, input.name)
      const book = await this.deps.readBook()
      const record = book[key] ?? emptyRecord(null)
      const gatewayToken = record.gatewayToken
      let tokenSource = gatewayToken ? '插件本地账本' : ''
      if (!gatewayToken) {
        // 账本丢了（换机 / 清过 storage）时，至少能告诉主人令牌存在但拿不回来。
        const keys = await listSecretKeys(this.deps.http, token, input.owner, input.name).catch(() => [] as string[])
        if (keys.includes(TOKEN_ENV)) {
          return {
            ok: false,
            message: '这个创空间有网关令牌密文，但插件本地账本里没有对应记录（可能换过机器）。为安全起见凭证不会从云端取回：可以在插件里对它「轮换令牌」生成新的。',
            owner: input.owner,
            name: input.name,
            url: '',
            baseUrl: publicUrl(studio.host),
            orcaUrl: orcaUrl(studio.host, record.template),
            token: '',
            template: record.template,
            pairingCode: null,
            pairingHint: '',
            tokenSource: '创空间密文（不可回读）',
            ttydPassword: ''
          }
        }
      }
      tokenSource = tokenSource || '无（尚未部署过本插件）'
      const pairing = await this.refreshPairing(studio, record, token)
      const result = await this.deps.readBook()
      result[key] = { ...(result[key] ?? record), ...pairing.patch, updatedAt: this.now() }
      await this.deps.writeBook(result)
      const usesTtyd = record.template === 'ttyd' || record.template === 'both'
      return {
        ok: Boolean(gatewayToken),
        message: gatewayToken ? '' : '这个创空间还没有网关令牌——不是本插件部署的，或令牌已轮换。点「轮换令牌」重新写一次。',
        owner: input.owner,
        name: input.name,
        url: accessUrl(studio.host, gatewayToken),
        baseUrl: publicUrl(studio.host),
        orcaUrl: orcaUrl(studio.host, record.template),
        token: gatewayToken,
        template: record.template,
        pairingCode: pairing.code || null,
        pairingHint: pairing.hint,
        tokenSource,
        ttydPassword: usesTtyd ? record.ttydPassword : ''
      }
    } catch (error) {
      return {
        ok: false,
        message: messageOf(error),
        owner: input.owner,
        name: input.name,
        url: '',
        baseUrl: '',
        orcaUrl: '',
        token: '',
        template: null,
        pairingCode: null,
        pairingHint: '',
        tokenSource: '',
        ttydPassword: ''
      }
    }
  }

  /** 生成新的网关令牌（必要时也轮换 ttyd 密码），写回创空间密文并重新部署。 */
  async rotateToken(input: StudioActionInput): Promise<AccessInfo & { ok: boolean; message: string }> {
    const key = studioKey(input.owner, input.name)
    try {
      const token = await this.token()
      const book = await this.deps.readBook()
      const record = book[key] ?? emptyRecord(null)
      const usesTtyd = record.template === 'ttyd' || record.template === 'both'
      const gatewayToken = newToken(32)
      const ttydPassword = usesTtyd ? newToken(16) : record.ttydPassword
      await setSecret(this.deps.http, token, input.owner, input.name, TOKEN_ENV, gatewayToken, 'Orca 创空间网关令牌（插件生成）')
      if (usesTtyd) {
        await setSecret(this.deps.http, token, input.owner, input.name, TTYD_PASSWORD_ENV, ttydPassword, 'ttyd 网页终端登录密码（插件生成）')
      }
      book[key] = {
        ...record,
        gatewayToken,
        ttydPassword: ttydPassword ?? '',
        note: '已轮换网关令牌并重新部署（旧令牌立即失效）',
        updatedAt: this.now()
      }
      await this.deps.writeBook(book)
      await deploy(this.deps.http, token, input.owner, input.name)
      this.changed()
      const base = await this.access(input)
      return { ...base, ok: true, message: '已写入新令牌并触发重新部署。注意：新令牌要等容器重新拉起后才生效。' }
    } catch (error) {
      return { ok: false, message: messageOf(error), owner: input.owner, name: input.name, url: '', baseUrl: '', orcaUrl: '', token: '', template: null, pairingCode: null, pairingHint: '', tokenSource: '', ttydPassword: '' }
    }
  }

  /**
   * 配对链接从哪来：orcad（orca serve）运行后可以用 `orca pair` 向它要一个连接码——
   * 也就是「在容器终端里跑 orca pair」这一步。插件不可能替主人在创空间终端里敲命令，
   * 所以面板给出确切命令，主人贴进去就能拿到 `orca://pair?...`。
   * 链接在 orca 重启后会换（旧链接在 --rotate 前仍有效），每次点「访问信息」都重新提示即可。
   * both 模板也跑 orcad，所以同样给配对提示。
   */
  private async refreshPairing(
    studio: StudioSummary,
    record: StudioRecord,
    token: string
  ): Promise<{ code: string; hint: string; patch: Partial<StudioRecord> }> {
    if (record.template !== 'orca' && record.template !== 'both') return { code: '', hint: '', patch: {} }
    const ready = studio.status === 'Running'
    // 优先从运行日志里抓 orcad 启动时打印的 `Pairing URL: orca://pair?...`，直接显示在面板里，
    // 主人不用自己去翻日志。running 但没有时给明确提示（等 orcad 启动完成 / 去日志查看）。
    let code = ''
    let hint = ''
    if (ready) {
      try {
        const lines = await getLogs(this.deps.http, token, studio.owner, studio.repoName, 'run', 500)
        // 平台日志顺序不保证（可能最新在前也可能最旧在前）：收集所有匹配，优先取带最大时间戳的一条，
        // 没有时间戳就取最后一条（真机观察到的顺序是最旧在前）。
        const matches: Array<{ code: string; at: number }> = []
        for (const line of lines) {
          const found = findPairingCode(line)
          if (!found) continue
          const ts = /\[(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})\]/.exec(line)
          matches.push({ code: found, at: ts ? Date.parse(`${ts[1]}T${ts[2]}`) || 0 : 0 })
        }
        if (matches.length) {
          const best = matches.reduce((a, b) => (b.at > a.at ? b : a))
          code = best.at > 0 ? best.code : matches[matches.length - 1].code
        }
      } catch {
        // 拉日志失败不影响访问信息其它内容；退回提示。
      }
      hint = code
        ? `已从运行日志取到配对链接（见下方）。在本机执行：orca environment add --name studio --pairing-code '<链接>'，或在 Orca「远端服务器 → 添加」里粘贴。链接在 orcad 重启后会更换，重新点「重新生成配对信息」即可刷新。`
        : `还没在运行日志里找到 orca://pair?...：orcad 可能仍在启动，稍后点「重新生成配对信息」刷新；也可到面板「日志 → 运行」里手动查找「Pairing URL」一行。`
    } else {
      hint = pairingHint(false, studio.status)
    }
    return {
      code: code || record.pairingCode,
      hint,
      patch: code && code !== record.pairingCode ? { pairingCode: code, pairingUpdatedAt: this.now() } : {}
    }
  }

  // ── 日志 ──────────────────────────────────────────────────────────────────
  async logs(input: LogsInput): Promise<StudioLogsOutput> {
    const key = studioKey(input.owner, input.name)
    try {
      const token = await this.token()
      const kinds: Array<'build' | 'run'> = input.kind === 'all' ? ['build', 'run'] : [input.kind]
      const book = await this.deps.readLogs()
      const existing = book[key] ?? []
      let seq = existing.reduce((max, entry) => Math.max(max, entry.seq), 0)
      const records: LogRecord[] = []
      for (const kind of kinds) {
        const lines = await getLogs(this.deps.http, token, input.owner, input.name, kind, input.pageSize ?? 200)
        records.push({ seq: ++seq, text: `──── ${kind === 'build' ? '构建日志' : '运行日志'}（平台最新在前）────`, at: this.now() })
        for (const line of lines) records.push({ seq: ++seq, text: line, at: this.now() })
      }
      // 平台日志没有稳定 id：序号只用于面板去重与「本次拉取」标记。
      const trimmed = [...existing, ...records].slice(-2000)
      book[key] = trimmed
      await this.deps.writeLogs(book)
      return { ok: true, message: '', entries: trimmed.map((entry) => ({ seq: entry.seq, text: entry.text })) }
    } catch (error) {
      return { ok: false, message: messageOf(error), entries: [] }
    }
  }

  /** 测试 / 面板「刷新」：直接重拉一次，不做救活。 */
  async refresh(): Promise<Snapshot> {
    return this.snapshot({ refresh: true })
  }
}

/** 明文变量（非秘密）写入：与 studio_api.set_variables 同口径，先列后 POST/PUT。 */
export async function setVariablesPlain(
  http: HttpFn,
  token: string,
  owner: string,
  repo: string,
  values: Record<string, string>
): Promise<void> {
  const { call } = await import('./modelscope')
  const data = await call(http, { method: 'GET', path: `/studios/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/variables`, token })
  const existing = new Set(
    (Array.isArray(data.variables) ? data.variables : [])
      .filter((item): item is Record<string, unknown> => item !== null && typeof item === 'object')
      .map((item) => String(item.key ?? ''))
  )
  for (const [key, value] of Object.entries(values)) {
    await call(http, {
      method: existing.has(key) ? 'PUT' : 'POST',
      path: `/studios/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/variables`,
      token,
      body: { key, value }
    })
  }
}

export const TTYD_LOGIN_HINT = `网页终端登录：用户名 ${TTYD_USER}，密码见「访问信息」里的 ttyd 密码`
