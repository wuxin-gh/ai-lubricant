// 右侧面板（components 面板，TSX 无构建步骤；Orca 加载时转译）。
// 业务都在 worker（src/worker.ts → src/service.ts）；面板只做展示与请求。
import {
  atom,
  Badge,
  Button,
  Card,
  Code,
  Collapsible,
  EmptyState,
  Heading,
  IconButton,
  Input,
  List,
  ListItem,
  plugin,
  read,
  Row,
  Select,
  Separator,
  set,
  shell,
  Spinner,
  Stack,
  Text,
  Textarea,
  update,
  type OrcaNode,
  type PanelContext
} from 'orca'
import type {
  AccessInfo,
  AccountState,
  CreateStudioOutput,
  HardwareOption,
  PluginSettingsView,
  Snapshot,
  StatusCategory,
  StudioLogsOutput,
  StudioRow,
  TemplateId,
  Visibility
} from './protocol'

type View = 'studios' | 'create' | 'access' | 'logs'

const EMPTY_SNAPSHOT: Snapshot = {
  account: { hasToken: false, owner: '', nickname: '', error: '' },
  studios: [],
  settings: {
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
  },
  templates: [],
  error: '',
  fetchedAt: 0
}

const snapshot = atom<Snapshot>(EMPTY_SNAPSHOT)
const busy = atom<string>('')
const notice = atom<string>('')
const noticeTone = atom<'info' | 'error'>('info')
const view = atom<View>('studios')

// 账号页输入
const tokenInput = atom<string>('')
// 新建表单
const formTemplate = atom<TemplateId | ''>('')
const formName = atom<string>('')
const formDisplay = atom<string>('')
const formHardware = atom<string>('')
const formVisibility = atom<Visibility | ''>('')
const hardwareOptions = atom<HardwareOption[]>([])
const hardwareMessage = atom<string>('')
// 访问信息 / 日志
const accessTarget = atom<string>('')
const accessInfo = atom<(AccessInfo & { ok: boolean; message: string }) | null>(null)
const accessReveal = atom<boolean>(false)
const logsText = atom<string>('')
const logsKind = atom<'all' | 'build' | 'run'>('all')

// 定时器（面板关闭即失效；worker 不做后台轮询，避免无人看时也在打 API）。
let pollTimer: ReturnType<typeof setInterval> | null = null
/** 面板关闭/重载时由 ctx.signal 置位；refresh() 的 promise 可能在关闭之后才 resolve。 */
let panelClosed = false
const stopPolling = (): void => {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

/** 首屏是否还在加载：快照从没回来过（fetchedAt === 0）就是加载中——单一真相，避免双原子不同步。 */
function isLoading(): boolean {
  return read(snapshot).fetchedAt === 0
}

function say(message: string, tone: 'info' | 'error' = 'info'): void {
  set(notice, message)
  set(noticeTone, tone)
}

function statusTone(status: string): 'success' | 'warning' | 'danger' | 'accent' | 'neutral' {
  if (status === 'Running') return 'success'
  if (status === 'Building' || status === 'Deploying' || status === 'Stopping' || status === 'Duplicating') return 'accent'
  if (status === 'Sleeping' || status === 'Stopped' || status === 'Initialized') return 'warning'
  if (status === 'BuildFailed' || status === 'DeployFailed') return 'danger'
  return 'neutral'
}

function findRow(target: string): StudioRow | undefined {
  return read(snapshot).studios.find((row) => `${row.owner}/${row.name}` === target)
}

async function refresh(force = false): Promise<void> {
  try {
    const next = await plugin.request('studio.snapshot', { refresh: force }, { timeoutMs: 100_000 })
    set(snapshot, next)
    // 接口打不开（worker 没起、版本不匹配）时也要把原因画出来，否则面板永远停在「加载中」。
    if (next.account?.hasToken) set(view, 'studios')
    if (next.error) say(next.error, 'error')
  } catch (error) {
    say(`刷新失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  }
}

function schedulePolling(seconds: number): void {
  stopPolling()
  if (panelClosed) return
  pollTimer = setInterval(() => {
    // 有任务在跑或用模板 A 时容器启动需要时间：按设置间隔刷新。
    void refresh(true)
  }, Math.max(15, seconds) * 1000)
}

async function saveToken(): Promise<void> {
  const token = read(tokenInput).trim()
  if (!token) {
    say('先粘贴 ModelScope 访问令牌（个人中心 → 访问令牌）', 'error')
    return
  }
  set(busy, 'saveToken')
  try {
    const result = await plugin.request('studio.saveToken', { token })
    say(result.message, result.ok ? 'info' : 'error')
    if (result.ok) {
      set(tokenInput, '')
      await refresh(false)
    }
  } finally {
    set(busy, '')
  }
}

async function clearToken(): Promise<void> {
  await plugin.request('studio.clearToken')
  set(snapshot, EMPTY_SNAPSHOT)
  say('已清除令牌')
}

async function openCreate(): Promise<void> {
  const settings = read(snapshot).settings
  set(formTemplate, read(formTemplate) || settings.defaultTemplate)
  set(formVisibility, read(formVisibility) || settings.defaultVisibility)
  set(view, 'create')
  if (!read(hardwareOptions).length) {
    try {
      const result = await plugin.request('studio.hardware')
      set(hardwareOptions, result.options)
      set(hardwareMessage, result.message)
    } catch (error) {
      set(hardwareMessage, String(error))
    }
  }
}

async function submitCreate(): Promise<void> {
  const template = read(formTemplate) || read(snapshot).settings.defaultTemplate
  set(busy, 'create')
  say('正在创建：建仓库 → 推 Dockerfile → 写密文令牌 → 部署 → 等容器 Running（最长约 12 分钟）…')
  try {
    const result: CreateStudioOutput = await plugin.request(
      'studio.create',
      {
        template,
        repoName: read(formName).trim() || undefined,
        displayName: read(formDisplay).trim() || undefined,
        hardware: read(formHardware) || undefined,
        visibility: (read(formVisibility) || undefined) as Visibility | undefined
      },
      { timeoutMs: 120_000 }
    )
    if (result.ok) {
      set(view, 'studios')
      say(result.message)
      set(formName, '')
      set(formDisplay, '')
      await refresh(true)
    } else {
      say(`${result.owner ? `${result.owner}/${result.name}：` : ''}${result.message}`, 'error')
      await refresh(true)
    }
  } catch (error) {
    say(`创建失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    set(busy, '')
  }
}

async function action(kind: 'deploy' | 'stop', row: StudioRow): Promise<void> {
  set(busy, `${kind}:${row.owner}/${row.name}`)
  try {
    const result =
      kind === 'deploy'
        ? await plugin.request('studio.deploy', { owner: row.owner, name: row.name, status: row.status }, { timeoutMs: 60_000 })
        : await plugin.request('studio.stop', { owner: row.owner, name: row.name }, { timeoutMs: 60_000 })
    say(result.message, result.ok ? 'info' : 'error')
    await refresh(true)
  } finally {
    set(busy, '')
  }
}

/**
 * 卡片主按钮「打开」：
 *  - 网页终端（ttyd / both）：在默认浏览器里打开带令牌地址 `/?token=…`，网关种 Cookie 直接进终端；
 *  - 远端 Orca（orca / both）：orcad 没有 web client，打开的是「访问信息」页（取配对链接），
 *    both 下同时给出网页终端入口。
 * 令牌只在点击时用来拼 URL 打开，不写日志、不进快照。openExternal 必须由点击手势触发。
 */
async function openStudio(row: StudioRow): Promise<void> {
  // 远端 Orca 单模板（orca）：orcad 没有网页客户端，浏览器打开只会 404。所以不开浏览器，
  // 直接进插件内「访问信息」并显示从运行日志取到的配对链接。
  if (row.template === 'orca') {
    await openAccess(row)
    say('远端 Orca 模板没有网页客户端：浏览器打开这个地址只会 404。请在「访问信息」里复制配对链接，用 orca environment add 接入。')
    return
  }
  const target = `${row.owner}/${row.name}`
  set(busy, `open:${target}`)
  try {
    const info = await plugin.request('studio.access', { owner: row.owner, name: row.name }, { timeoutMs: 60_000 })
    if (!info.token || !info.url) {
      // 没有令牌（不是本插件部署 / 账本丢失）：退回到访问信息页说明。
      await openAccess(row)
      say(info.message || '没有可用的网关令牌，已打开访问信息页。', 'error')
      return
    }
    // 网页终端（ttyd 模板，或 both 的 `/`）：带令牌地址种 Cookie 后直达终端。
    const result = await shell.openExternal(info.url)
    if (!result.opened) {
      say(
        result.reason === 'cancelled'
          ? '已取消打开。可到「访问信息」里复制带令牌地址手动打开。'
          : '当前环境无法直接打开浏览器（需要在 Orca 桌面端的点击手势下）。可到「访问信息」里复制地址。',
        'error'
      )
    } else {
      say(`已在默认浏览器打开 ${target} 的网页终端（带令牌地址会自动种 Cookie）。远端 Orca 的配对链接在「访问信息」里。`)
    }
  } catch (error) {
    say(`打开失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    set(busy, '')
  }
}

/** 远端 Orca 模式下「打开」的目标：直接用 orca 客户端配对（复制配对链接 / 打开访问信息）。 */
async function openOrcaPairing(row: StudioRow): Promise<void> {
  await openAccess(row)
}

async function openAccess(row: StudioRow): Promise<void> {
  const target = `${row.owner}/${row.name}`
  set(accessTarget, target)
  set(accessInfo, null)
  set(accessReveal, false)
  set(view, 'access')
  set(busy, `access:${target}`)
  try {
    const info = await plugin.request('studio.access', { owner: row.owner, name: row.name }, { timeoutMs: 60_000 })
    set(accessInfo, info)
  } catch (error) {
    say(`读取访问信息失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    set(busy, '')
  }
}

async function rotateToken(): Promise<void> {
  const [owner, name] = read(accessTarget).split('/')
  if (!owner || !name) return
  set(busy, 'rotate')
  try {
    const info = await plugin.request('studio.rotateToken', { owner, name }, { timeoutMs: 90_000 })
    set(accessInfo, info)
    set(accessReveal, true)
    say(info.message, info.ok ? 'info' : 'error')
  } finally {
    set(busy, '')
  }
}

/**
 * 复制到剪贴板：**三级兜底**，绝不静默失败（用 `navigator.clipboard.writeText` 单独的写法在 Orca
 * 面板里可能不可用或静默失败，真机「复制按钮没反应」就是这么来的）。
 *  1) `navigator.clipboard.writeText`（需要安全上下文 + 用户手势）；
 *  2) `document.execCommand('copy')`：临时 textarea 选中后复制（老 WebView / 非安全上下文保底）；
 *  3) 前两者都失败：把文本放进一个**可选中**的 textarea（copyFallback 原子，渲染在通知下方），
 *     并提示「请手动选中复制」——至少用户拿得到内容，不是只弹一句「失败」。
 * 抽成纯函数是为了能单测三级兜底（不依赖真实 DOM / 剪贴板）。
 */
export type CopyResult = 'clipboard' | 'execCommand' | 'manual'

type CopyEnv = {
  clipboard?: { writeText?: (text: string) => Promise<void> }
  execCommand?: (text: string) => boolean
}

/** 当前浏览器环境里可用的复制通道（缺省就是从 globalThis 取，单测可注入假的）。 */
function copyEnv(): CopyEnv {
  const g = globalThis as {
    navigator?: { clipboard?: { writeText?: (text: string) => Promise<void> } }
    document?: Document
  }
  return { clipboard: g.navigator?.clipboard, execCommand: (text) => execCommandCopy(g.document, text) }
}

function execCommandCopy(doc: Document | undefined, text: string): boolean {
  // 仅在浏览器环境（有 document）里可用；Orca 面板运行在 WebView 中。
  if (!doc || typeof doc.execCommand !== 'function' || typeof doc.createElement !== 'function') return false
  const area = doc.createElement('textarea')
  area.value = text
  area.setAttribute('readonly', '')
  // 放到视口内但视觉上不可见，避免页面跳动；保留可选中性。
  area.style.position = 'fixed'
  area.style.top = '0'
  area.style.left = '0'
  area.style.width = '1px'
  area.style.height = '1px'
  area.style.padding = '0'
  area.style.border = 'none'
  area.style.outline = 'none'
  area.style.boxShadow = 'none'
  area.style.background = 'transparent'
  area.style.opacity = '0'
  doc.body?.appendChild(area)
  try {
    area.focus()
    area.select()
    if (typeof area.setSelectionRange === 'function') area.setSelectionRange(0, text.length)
    return doc.execCommand('copy')
  } catch {
    return false
  } finally {
    area.remove()
  }
}

/** 按 1→2→3 依次尝试；返回实际生效的通道。空文本直接算失败（不装作复制成功）。 */
export async function copyText(text: string, env: CopyEnv = copyEnv()): Promise<CopyResult> {
  if (!text) return 'manual'
  // 1) 现代剪贴板 API（可能 rejected，也可能不存在）。
  try {
    if (env.clipboard?.writeText) {
      await env.clipboard.writeText(text)
      return 'clipboard'
    }
  } catch {
    // 落到下一级。
  }
  // 2) execCommand 兜底。
  try {
    if (env.execCommand && env.execCommand(text)) return 'execCommand'
  } catch {
    // 落到下一级。
  }
  // 3) 交给调用方展示可选中文本（不静默失败）。
  return 'manual'
}

const copyFallback = atom<string>('')

async function copy(text: string, label: string): Promise<void> {
  if (!text) {
    say(`没有可复制的${label}`, 'error')
    return
  }
  const result = await copyText(text)
  if (result === 'manual') {
    set(copyFallback, text)
    say(`自动复制${label}失败：已把内容放到下方文本框，请手动选中复制。`, 'error')
    return
  }
  set(copyFallback, '')
  say(`已复制${label}`)
}

async function openLogs(row: StudioRow): Promise<void> {
  const target = `${row.owner}/${row.name}`
  set(accessTarget, target)
  set(logsText, '')
  set(view, 'logs')
  await loadLogs(row.owner, row.name)
}

async function loadLogs(owner: string, name: string): Promise<void> {
  set(busy, 'logs')
  try {
    const result: StudioLogsOutput = await plugin.request(
      'studio.logs',
      { owner, name, kind: read(logsKind), pageSize: 200 },
      { timeoutMs: 60_000 }
    )
    if (!result.ok) say(result.message, 'error')
    set(logsText, result.entries.map((entry) => entry.text).join('\n'))
  } finally {
    set(busy, '')
  }
}

export function setup(ctx: PanelContext): void {
  ctx.subscriptions.push(
    plugin.on('studio.snapshot', (next) => {
      // 推送的就是完整快照：直接替换；加载态由 fetchedAt 派生，不会卡在「加载中」。
      set(snapshot, next)
      if (next.error) say(next.error, 'error')
    })
  )
  panelClosed = false
  ctx.subscriptions.push({
    dispose: () => {
      panelClosed = true
      stopPolling()
    }
  })
  void refresh(false).then(() => {
    schedulePolling(read(snapshot).settings.refreshIntervalSec)
  })
}

// ── 子视图 ──────────────────────────────────────────────────────────────────

function AccountBanner(props: { account: AccountState; busyToken: boolean }): OrcaNode {
  const { account, busyToken } = props
  if (account.hasToken) {
    return (
      <Card title="账号">
        <Stack gap="xs">
          <Row gap="xs" align="center" wrap>
            <Badge tone="success">已连接</Badge>
            <Text size="sm">{account.nickname || account.owner}</Text>
            <Text size="xs" muted>
              owner = {account.owner || '（刷新后解析）'}
            </Text>
          </Row>
          {account.error ? <Text size="xs" tone="danger">{account.error}</Text> : null}
          <Row gap="xs">
            <Button size="sm" variant="ghost" onPress={() => void refresh(true)}>重新校验</Button>
            <Button size="sm" variant="ghost" tone="danger" onPress={() => void clearToken()}>清除令牌</Button>
          </Row>
        </Stack>
      </Card>
    )
  }
  return (
    <Card
      title="连接 ModelScope"
      description="粘贴访问令牌（ModelScope 个人中心 → 访问令牌）。令牌只存在本插件的加密 secrets 里，不落仓库、不返回给面板。"
    >
      <Stack gap="sm">
        <Input
          label="ModelScope 访问令牌"
          type="password"
          placeholder="粘贴令牌…"
          value={read(tokenInput)}
          onChange={(value) => set(tokenInput, value)}
          onSubmit={() => void saveToken()}
        />
        <Row gap="xs">
          <Button size="sm" onPress={() => void saveToken()} disabled={busyToken}>
            {busyToken ? '校验中…' : '保存并验证'}
          </Button>
          <Button size="sm" variant="ghost" onPress={() => void plugin.request('studio.clearToken').then(() => refresh(false))}>
            清除本地令牌
          </Button>
        </Row>
      </Stack>
    </Card>
  )
}

/** 卡片上的状态分支：用服务端给的 category，旧快照缺字段时按 status 兜底推一遍。 */
function rowCategory(row: StudioRow): StatusCategory {
  if (row.category) return row.category
  if (row.status === 'Running') return 'running'
  if (row.status === 'Building' || row.status === 'Deploying' || row.status === 'Stopping' || row.status === 'Duplicating') return 'in_flight'
  if (row.status === 'Sleeping' || row.status === 'Stopped' || row.status === 'Initialized') return 'sleeping'
  if (row.status === 'BuildFailed' || row.status === 'DeployFailed') return 'failed'
  return 'other'
}

function templateLabel(template: TemplateId | null): string {
  if (template === 'orca') return '远端 Orca'
  if (template === 'ttyd') return '网页终端'
  if (template === 'both') return '两者都要'
  return ''
}

function StudioCard(props: { row: StudioRow; busyKey: string }): OrcaNode {
  const row = props.row
  const key = `${row.owner}/${row.name}`
  const category = rowCategory(row)
  const working = props.busyKey.endsWith(key) || Boolean(row.job)
  // 构建/部署/停止中：所有动作禁用，只显示进度步骤（job 或按状态给一句）。
  const inFlight = category === 'in_flight'
  const running = category === 'running'
  const sleeping = category === 'sleeping'
  // deploy 文案按状态区分：休眠/停止/已初始化叫「唤醒」，其余叫「重新部署」；运行中的卡片绝不出现「唤醒」。
  const deployLabel = sleeping ? '唤醒' : '重新部署'
  const progressText = row.job?.step ?? `${row.statusLabel}中，请稍候`
  return (
    <Card>
      <Stack gap="xs">
        <Row justify="between" align="center" gap="xs" wrap>
          <Row gap="xs" align="center" wrap>
            <Text weight="semibold">{row.displayName || row.name}</Text>
            <Badge tone={statusTone(row.status)}>{row.statusLabel}</Badge>
            {row.template ? <Badge tone={row.template === 'orca' || row.template === 'both' ? 'accent' : 'neutral'}>{templateLabel(row.template)}</Badge> : null}
            {row.hasGatewayToken ? <Badge tone="success">有网关令牌</Badge> : null}
            {!row.managed ? <Badge>其它</Badge> : null}
          </Row>
          <Text size="xs" muted>
            {key}
          </Text>
        </Row>
        <Text size="xs" muted>
          {row.hardware || '（硬件未知）'} · {row.visibility || '?'} · {row.host || '（地址未知）'}
        </Text>
        {row.errorMessage ? <Text size="xs" tone="danger">{row.errorMessage}</Text> : null}
        {inFlight ? <Text size="xs" tone="accent">{progressText}…</Text> : null}
        {!inFlight && row.job ? <Text size="xs" tone="accent">{row.job.step}…</Text> : null}
        {!row.job && row.note ? <Text size="xs" muted>{row.note}</Text> : null}
        {(row.template === 'orca' || row.template === 'both') && row.pairingCode ? (
          <Row gap="xs" align="center" wrap>
            <Text size="xs" muted>配对链接</Text>
            <Code>{row.pairingCode}</Code>
            <IconButton icon="copy" label="复制配对链接" size="sm" onPress={() => void copy(row.pairingCode, '配对链接')} />
          </Row>
        ) : null}
        {row.template === 'orca' && running && !row.pairingCode ? (
          <Text size="xs" muted>配对链接稍后自动出现（从运行日志取）；也可去「日志 → 运行」看 Pairing URL 一行。</Text>
        ) : null}
        <Row gap="xs" wrap>
          {inFlight ? (
            <Button size="sm" variant="outline" icon="play" disabled>
              {row.statusLabel}中…
            </Button>
          ) : running ? (
            <Button size="sm" icon="open-external" disabled={working} onPress={() => void openStudio(row)}>
              打开
            </Button>
          ) : (
            <Button size="sm" icon="play" disabled={working} onPress={() => void action('deploy', row)}>
              {deployLabel}
            </Button>
          )}
          {running || category === 'failed' || category === 'other' ? (
            <Button size="sm" variant="outline" icon="refresh" disabled={working || inFlight} onPress={() => void action('deploy', row)}>
              重新部署
            </Button>
          ) : null}
          {running ? (
            <Button size="sm" variant="ghost" icon="stop" disabled={working} onPress={() => void action('stop', row)}>
              停止
            </Button>
          ) : null}
          {!running ? (
            <Button size="sm" variant="ghost" icon="link" disabled={inFlight} onPress={() => void openAccess(row)}>
              访问信息
            </Button>
          ) : null}
          <Button size="sm" variant="ghost" icon="file-text" onPress={() => void openLogs(row)}>
            查看日志
          </Button>
        </Row>
      </Stack>
    </Card>
  )
}

function CreateView(): OrcaNode {
  const settings = read(snapshot).settings
  const template = read(formTemplate) || settings.defaultTemplate
  const info = read(snapshot).templates.find((item) => item.id === template)
  const visibility = read(formVisibility) || settings.defaultVisibility
  const hardware = read(hardwareOptions)
  const options = [
    { value: '', label: '平台默认（免费档）' },
    ...hardware.map((item) => ({ value: item.name, label: item.label, disabled: !item.supported }))
  ]
  return (
    <Stack gap="md">
      <Row justify="between" align="center">
        <Heading level={2}>新建并一键部署</Heading>
        <Button size="sm" variant="ghost" onPress={() => set(view, 'studios')}>返回</Button>
      </Row>
      <Card>
        <Stack gap="sm">
          <Select
            label="模板"
            value={template}
            options={(read(snapshot).templates.length
              ? read(snapshot).templates
              : [
                  { id: 'both', name: '两者都要（推荐）', summary: '', details: [] },
                  { id: 'orca', name: 'Orca 远端服务器', summary: '', details: [] },
                  { id: 'ttyd', name: '网页终端', summary: '', details: [] }
                ]
            ).map((item) => ({ value: item.id, label: item.name }))}
            onChange={(value) => set(formTemplate, value === 'ttyd' ? 'ttyd' : value === 'both' ? 'both' : 'orca')}
          />
          {info ? (
            <Text size="xs" muted>
              {info.summary}
            </Text>
          ) : null}
          {info?.details.length ? (
            <Collapsible title="这个模板在容器里做什么">
              <Stack gap="xs">
                {info.details.map((line) => (
                  <Text size="xs" muted>
                    • {line}
                  </Text>
                ))}
              </Stack>
            </Collapsible>
          ) : null}
          <Input
            label="创空间名称（可空）"
            placeholder={`留空自动生成 orca-${template}-xxxx`}
            value={read(formName)}
            onChange={(value) => set(formName, value)}
          />
          <Input
            label="显示名称（可空）"
            placeholder="例如：Orca 远端"
            value={read(formDisplay)}
            onChange={(value) => set(formDisplay, value)}
          />
          <Select
            label="硬件"
            value={read(formHardware)}
            options={options}
            onChange={(value) => set(formHardware, value)}
          />
          {read(hardwareMessage) ? <Text size="xs" tone="warning">{read(hardwareMessage)}</Text> : null}
          <Select
            label="可见性"
            value={visibility}
            options={[
              { value: 'protected', label: 'protected（体验公开、代码隐藏）' },
              { value: 'private', label: 'private（都不公开，外部客户端打不开）' },
              { value: 'public', label: 'public（代码也公开）', disabled: !settings.allowPublic }
            ]}
            onChange={(value) => set(formVisibility, value as Visibility)}
          />
          <Text size="xs" muted>
            网关鉴权默认开启、不可关闭：容器只监听 7860，随机令牌存在创空间密文变量里，没令牌一律 401。
          </Text>
          <Button onPress={() => void submitCreate()} disabled={read(busy) === 'create'}>
            {read(busy) === 'create' ? '部署中…（这一步要几分钟）' : '创建并部署'}
          </Button>
        </Stack>
      </Card>
    </Stack>
  )
}

function AccessView(): OrcaNode {
  const info = read(accessInfo)
  const row = findRow(read(accessTarget))
  const template = info?.template ?? row?.template ?? null
  if (!info) {
    return (
      <Stack gap="sm">
        <Row justify="between" align="center">
          <Heading level={2}>访问信息</Heading>
          <Button size="sm" variant="ghost" onPress={() => set(view, 'studios')}>返回</Button>
        </Row>
        <Spinner label="读取中" />
      </Stack>
    )
  }
  return (
    <Stack gap="md">
      <Row justify="between" align="center">
        <Heading level={2}>访问信息</Heading>
        <Button size="sm" variant="ghost" onPress={() => set(view, 'studios')}>返回</Button>
      </Row>
      {info.message ? <Text size="xs" tone={info.ok ? 'neutral' : 'warning'}>{info.message}</Text> : null}
      <Card title="地址">
        <Stack gap="xs">
          <Text size="xs" muted>体验页（裸地址，打开会提示需要令牌）</Text>
          <Row gap="xs" align="center" wrap>
            <Text size="sm">{info.baseUrl || '（未知）'}</Text>
            {info.baseUrl ? <IconButton icon="copy" label="复制裸地址" size="sm" onPress={() => void copy(info.baseUrl, '地址')} /> : null}
          </Row>
          {info.orcaUrl && info.orcaUrl !== info.baseUrl ? (
            <Row gap="xs" align="center" wrap>
              <Text size="xs" muted>远端 Orca（orcad，给 Orca 客户端用）</Text>
              <Code>{info.orcaUrl}</Code>
              <IconButton icon="copy" label="复制 orca 地址" size="sm" onPress={() => void copy(info.orcaUrl, 'orca 地址')} />
            </Row>
          ) : null}
          <Separator />
          <Text size="xs" muted>带令牌的地址（打开即种 Cookie，之后直接刷新即可）</Text>
          {info.token ? (
            <Stack gap="xs">
              <Row gap="xs" align="center" wrap>
                <Code>{read(accessReveal) ? info.url : `${info.baseUrl}/?token=${'•'.repeat(16)}`}</Code>
                <Button size="sm" variant="ghost" onPress={() => update(accessReveal, (on) => !on)}>
                  {read(accessReveal) ? '隐藏' : '显示'}
                </Button>
                <IconButton icon="copy" label="复制带令牌地址" size="sm" onPress={() => void copy(info.url, '带令牌地址')} />
                <Button
                  size="sm"
                  variant="outline"
                  icon="open-external"
                  onPress={() => {
                    void shell.openExternal(info.url).then((result) => {
                      say(result.opened ? '已在默认浏览器打开网页终端。' : '打开被取消，可复制带令牌地址手动打开。', result.opened ? 'info' : 'error')
                    })
                  }}
                >
                  在浏览器打开
                </Button>
              </Row>
              {read(accessReveal) ? (
                <Row gap="xs" align="center" wrap>
                  <Text size="xs" muted>令牌来源：{info.tokenSource}</Text>
                  <Code>{info.token}</Code>
                  <IconButton icon="copy" label="复制令牌" size="sm" onPress={() => void copy(info.token, '令牌')} />
                </Row>
              ) : null}
            </Stack>
          ) : null}
        </Stack>
      </Card>
      {template === 'orca' || template === 'both' ? (
        <Card title={template === 'both' ? '接入方式（远端 Orca：orcad）' : '接入方式（模板 A：Orca 远端服务器）'}>
          <Stack gap="xs">
            <Text size="xs">{info.pairingHint}</Text>
            {info.pairingCode ? (
              <Row gap="xs" align="center" wrap>
                <Code>{info.pairingCode}</Code>
                <IconButton icon="copy" label="复制配对链接" size="sm" onPress={() => void copy(info.pairingCode ?? '', '配对链接')} />
              </Row>
            ) : null}
            <Text size="xs" muted>
              拿到 orca://pair?... 后在本机执行：orca environment add --name studio --pairing-code "&lt;链接&gt;"，或在 Orca 的「远端服务器 → 添加」里粘贴。
              {template === 'both' && info.orcaUrl ? ` 配对地址为 ${info.orcaUrl}（链接里的 endpoint 已带 /orca 子路径）。` : ''}
            </Text>
          </Stack>
        </Card>
      ) : null}
      {template === 'ttyd' || template === 'both' ? (
        <Card title="网页终端登录（ttyd）">
          <Stack gap="xs">
            <Text size="xs">用户名：orca</Text>
            {info.ttydPassword ? (
              <Row gap="xs" align="center" wrap>
                <Text size="xs">密码：</Text>
                <Code>{read(accessReveal) ? info.ttydPassword : '•'.repeat(16)}</Code>
                <IconButton icon="copy" label="复制 ttyd 密码" size="sm" onPress={() => void copy(info.ttydPassword, 'ttyd 密码')} />
              </Row>
            ) : (
              <Text size="xs" tone="warning">
                本地账本里没有 ttyd 密码（可能不是本机部署的）。点「轮换令牌」会重新生成网关令牌和 ttyd 密码并重新部署。
              </Text>
            )}
            <Text size="xs" muted>
              先过网关令牌（所有请求含 WebSocket），再过 ttyd 自己的 Basic Auth。要换密码请点「轮换令牌」，会一起重新生成并重新部署。
              {template === 'both' ? ' both 模式下网页终端在根路径 /，远端 Orca 在 /orca。' : ''}
            </Text>
          </Stack>
        </Card>
      ) : null}
      <Row gap="xs">
        <Button size="sm" variant="outline" icon="refresh" onPress={() => void rotateToken()} disabled={read(busy) === 'rotate'}>
          轮换令牌并重新部署
        </Button>
        <Button
          size="sm"
          variant="ghost"
          icon="refresh"
          onPress={() => {
            const [owner, name] = read(accessTarget).split('/')
            if (owner && name) {
              void plugin.request('studio.access', { owner, name }).then((next) => set(accessInfo, next))
            }
          }}
        >
          重新生成配对信息
        </Button>
      </Row>
    </Stack>
  )
}

function LogsView(): OrcaNode {
  const [owner, name] = read(accessTarget).split('/')
  return (
    <Stack gap="md">
      <Row justify="between" align="center">
        <Heading level={2}>日志 · {read(accessTarget)}</Heading>
        <Button size="sm" variant="ghost" onPress={() => set(view, 'studios')}>返回</Button>
      </Row>
      <Row gap="xs" align="center" wrap>
        <Select
          label="类型"
          value={read(logsKind)}
          options={[
            { value: 'all', label: '构建 + 运行' },
            { value: 'build', label: '仅构建' },
            { value: 'run', label: '仅运行' }
          ]}
          onChange={(value) => set(logsKind, value as 'all' | 'build' | 'run')}
        />
        <Button size="sm" variant="outline" icon="refresh" disabled={read(busy) === 'logs'} onPress={() => owner && name && void loadLogs(owner, name)}>
          拉取最新
        </Button>
        <IconButton icon="copy" label="复制全部日志" size="sm" onPress={() => void copy(read(logsText), '日志')} />
      </Row>
      {read(busy) === 'logs' ? <Spinner label="拉取中" /> : null}
      <Textarea label="日志" labelHidden rows={20} value={read(logsText) || '（还没有日志）'} />
    </Stack>
  )
}

function StudiosView(): OrcaNode {
  const snap = read(snapshot)
  if (isLoading()) {
    return (
      <Stack gap="sm" align="start">
        <Heading level={1}>ModelScope 创空间</Heading>
        <Spinner label="加载中" />
      </Stack>
    )
  }
  return (
    <Stack gap="md">
      <Row justify="between" align="center" wrap gap="xs">
        <Heading level={1}>ModelScope 创空间</Heading>
        <Row gap="xs">
          <Button size="sm" icon="add" onPress={() => void openCreate()} disabled={!snap.account.hasToken}>
            新建并部署
          </Button>
          <Button size="sm" variant="ghost" icon="refresh" onPress={() => void refresh(true)}>
            刷新
          </Button>
        </Row>
      </Row>
      {snap.studios.length === 0 && !snap.account.error ? (
        <EmptyState
          title={snap.account.hasToken ? '还没有创空间' : '先连接 ModelScope'}
          description={snap.account.hasToken ? '点「新建并部署」：插件会建仓库、推 Dockerfile、写随机网关令牌、部署并等到运行中。' : ''}
          icon="cloud"
        />
      ) : null}
      {snap.studios.length > 0 ? (
        <Stack gap="sm">
          {snap.studios.map((row) => (
            <StudioCard row={row} busyKey={read(busy)} />
          ))}
        </Stack>
      ) : null}
      {snap.studios.length ? (
        <Collapsible title="列表里没有我的托管创空间？">
          <List label="排障">
            <ListItem title="列表按 owner 过滤" description="只列当前令牌 owner 名下的创空间；组织名下的需要换令牌。刷新会重新解析。" />
            <ListItem title="网关令牌找不到" description="账本只在建它的那台机器上。换机器后对创空间点「访问信息 → 轮换令牌」重新生成。" />
          </List>
        </Collapsible>
      ) : null}
    </Stack>
  )
}

export default function Panel() {
  const current = read(view)
  const snap = read(snapshot)
  return (
    <Stack gap="md">
      {notice ? (
        <Text size="xs" tone={read(noticeTone) === 'error' ? 'danger' : 'neutral'}>
          {read(notice)}
        </Text>
      ) : null}
      {read(copyFallback) ? (
        // 自动复制失败时的兜底：给一个可选中的文本框，用户能手动复制（不静默失败）。
        <Textarea label="手动复制" rows={2} value={read(copyFallback)} />
      ) : null}
      {current !== 'studios' ? null : <AccountBanner account={snap.account} busyToken={read(busy) === 'saveToken'} />}
      {current === 'studios' ? <StudiosView /> : null}
      {current === 'create' ? <CreateView /> : null}
      {current === 'access' ? <AccessView /> : null}
      {current === 'logs' ? <LogsView /> : null}
      {read(busy) && read(busy) !== 'saveToken' && read(busy) !== 'create' && read(busy) !== 'logs' ? (
        <Text size="xs" tone="accent">{read(busy)}…</Text>
      ) : null}
      {current !== 'studios' ? null : (
        <Text size="xs" muted>
          设置（刷新间隔 / 自动唤醒 / 发行包地址）在 Orca「设置 → 插件 → ModelScope 创空间」里。
        </Text>
      )}
    </Stack>
  )
}

export type { PluginSettingsView }
