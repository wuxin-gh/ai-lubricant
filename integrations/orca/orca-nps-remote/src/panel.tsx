// 右侧面板（components 面板，TSX 无构建步骤；Orca 加载时转译）。
// 业务都在 worker（src/worker.ts → src/service.ts）；面板只做展示与请求。
//
// 安全 UI 约定：
// * vkey 只用 password 输入框录入，保存后只说「已保存」，绝不回显；
// * 一键暴露 / 生成配对 / 手机连接入口是破坏性 + 涉公网操作：先弹风险确认，主确认后才发请求；
// * 配对链接 / 网页链接含能力凭据，默认遮住，点「显示」才出现，离开视图即清除内存中的 offer；
// * 快捷入口只保存普通 http(s) 链接；打开必须由用户手势触发并经宿主 shell.openExternal 同意；
// * 已配对设备只读展示，不提供误触撤销按钮，只提示 orca pair revoke <id>。
import {
  atom,
  Badge,
  Button,
  Callout,
  Card,
  Code,
  Collapsible,
  EmptyState,
  Heading,
  IconButton,
  Input,
  plugin,
  read,
  Row,
  Separator,
  set,
  shell,
  Spinner,
  Stack,
  Switch,
  Text,
  Textarea,
  type OrcaNode,
  type PanelContext
} from 'orca'
import type {
  GeneratePairingOutput,
  LegacyImportOutput,
  NpcStatus,
  OrcaConnectPreview,
  OrcaDeviceView,
  SettingsView,
  ShortcutRow,
  Snapshot,
  TunnelRow
} from './protocol'

type View = 'main' | 'tunnel' | 'pairing' | 'mobile'

const EMPTY_SNAPSHOT: Snapshot = {
  hasVkey: false,
  tunnels: [],
  npc: {
    state: 'stopped',
    stateLabel: '已停止',
    pid: null,
    startedAt: null,
    onlineAt: null,
    lastError: '',
    retries: 0,
    activeTunnelIds: [],
    logs: []
  },
  settings: {
    npsDomain: 'xxx.21497624.xyz',
    bridgePort: 8024,
    npcPath: '',
    orcaLocalPort: 6768,
    orcaBinary: '',
    legacyConfigPath: ''
  },
  orcaRemoteAddress: '',
  orcaLocalReachable: false,
  legacyNpc: { present: false, pids: [], hint: '' },
  shortcuts: [],
  capabilities: { httpApiHost: false, dynamicQrImage: false, externalOpen: true },
  error: '',
  fetchedAt: 0
}

const snapshot = atom<Snapshot>(EMPTY_SNAPSHOT)
const busy = atom<string>('')
const notice = atom<string>('')
const noticeTone = atom<'info' | 'error'>('info')
const view = atom<View>('main')

// vkey 输入
const vkeyInput = atom<string>('')

// 隧道表单
const formId = atom<string>('')
const formName = atom<string>('')
const formLocalHost = atom<string>('127.0.0.1')
const formLocalPort = atom<string>('')
const formServerPort = atom<string>('')

// 一键暴露表单（公网端口）
const exposePort = atom<string>('')
const exposeBusy = atom<boolean>(false)
// 两步确认：只有主人再点一次「确认暴露（公网）」才真正连公网
const confirmExpose = atom<boolean>(false)

// 从 DSH 配置导入（两步确认；vkey 不回显）
const confirmImport = atom<boolean>(false)
const importResult = atom<LegacyImportOutput | null>(null)
// 停止 DSH 遗留 npc（两步确认）
const confirmStopLegacy = atom<boolean>(false)

// 配对（runtime pairing 链接视图）
const pairing = atom<GeneratePairingOutput | null>(null)
const pairingReveal = atom<boolean>(false)
// 两步确认：只有主人再点一次「确认生成」才真正调用 orca pair
const confirmPairing = atom<boolean>(false)

// 手机 / 网页连接预览（内存临时，离开视图即清除）
const connectPreview = atom<OrcaConnectPreview | null>(null)
const connectReveal = atom<boolean>(false)
const confirmConnect = atom<boolean>(false)
const devices = atom<OrcaDeviceView[] | null>(null)
const devicesRevokeHint = atom<string>('')

// 快捷入口表单
const shortcutFormOpen = atom<boolean>(false)
const shortcutFormId = atom<string>('')
const shortcutTitle = atom<string>('')
const shortcutUrl = atom<string>('')
const shortcutDescription = atom<string>('')

function isLoading(): boolean {
  return read(snapshot).fetchedAt === 0
}

function say(message: string, tone: 'info' | 'error' = 'info'): void {
  set(notice, message)
  set(noticeTone, tone)
}

function npcTone(state: NpcStatus['state']): 'success' | 'accent' | 'warning' | 'danger' | 'neutral' {
  if (state === 'online') return 'success'
  if (state === 'starting' || state === 'reconnecting') return 'accent'
  if (state === 'failed') return 'danger'
  return 'neutral'
}

function formatTime(ms: number | null): string {
  if (ms === null || !Number.isFinite(ms)) return '无记录'
  const date = new Date(ms)
  if (Number.isNaN(date.getTime())) return '无记录'
  const pad = (value: number): string => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

async function refresh(probe = false): Promise<void> {
  try {
    const next = await plugin.request('nps.snapshot', { probe })
    set(snapshot, next)
    if (next.error) say(next.error, 'error')
  } catch (error) {
    say(`刷新失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  }
}

async function saveVkey(): Promise<void> {
  const vkey = read(vkeyInput).trim()
  if (!vkey) {
    say('先填入客户端 vkey（服务端该客户端条目的「验证密钥」）', 'error')
    return
  }
  set(busy, 'saveVkey')
  try {
    const result = await plugin.request('nps.saveVkey', { vkey })
    say(result.message, result.ok ? 'info' : 'error')
    if (result.ok) {
      set(vkeyInput, '')
      await refresh(false)
    }
  } finally {
    set(busy, '')
  }
}

async function clearVkey(): Promise<void> {
  set(busy, 'clearVkey')
  try {
    const result = await plugin.request('nps.clearVkey')
    say(result.message, result.ok ? 'info' : 'error')
    await refresh(false)
  } finally {
    set(busy, '')
  }
}

function openNewTunnel(): void {
  set(formId, '')
  set(formName, '')
  set(formLocalHost, '127.0.0.1')
  set(formLocalPort, '')
  set(formServerPort, '')
  set(view, 'tunnel')
}

function openEditTunnel(row: TunnelRow): void {
  set(formId, row.id)
  set(formName, row.name)
  set(formLocalHost, row.localHost)
  set(formLocalPort, String(row.localPort))
  set(formServerPort, String(row.serverPort))
  set(view, 'tunnel')
}

async function submitTunnel(): Promise<void> {
  set(busy, 'saveTunnel')
  try {
    const id = read(formId).trim()
    const result = await plugin.request('nps.saveTunnel', {
      ...(id ? { id } : {}),
      name: read(formName).trim(),
      localHost: read(formLocalHost).trim() || '127.0.0.1',
      localPort: Number(read(formLocalPort)),
      serverPort: Number(read(formServerPort))
    })
    say(result.message, result.ok ? 'info' : 'error')
    if (result.ok) {
      set(view, 'main')
      await refresh(true)
    }
  } catch (error) {
    say(`保存失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    set(busy, '')
  }
}

async function deleteTunnel(row: TunnelRow): Promise<void> {
  set(busy, `delete:${row.id}`)
  try {
    const result = await plugin.request('nps.deleteTunnel', { id: row.id })
    say(result.message, result.ok ? 'info' : 'error')
    await refresh(true)
  } finally {
    set(busy, '')
  }
}

async function toggleTunnel(row: TunnelRow, enabled: boolean): Promise<void> {
  set(busy, `toggle:${row.id}`)
  try {
    const result = await plugin.request('nps.toggleTunnel', { id: row.id, enabled })
    say(result.message, result.ok ? 'info' : 'error')
    await refresh(false)
  } finally {
    set(busy, '')
  }
}

async function startNpc(): Promise<void> {
  set(busy, 'startNpc')
  try {
    const result = await plugin.request('nps.startNpc')
    say(result.message, result.ok ? 'info' : 'error')
    await refresh(true)
  } finally {
    set(busy, '')
  }
}

async function stopNpc(): Promise<void> {
  set(busy, 'stopNpc')
  try {
    const result = await plugin.request('nps.stopNpc')
    say(result.message, result.ok ? 'info' : 'error')
    await refresh(false)
  } finally {
    set(busy, '')
  }
}

/**
 * 一键暴露本机 Orca：破坏性 + 涉公网。第一步只弹确认（设 confirmExpose），
 * 第二步主人在确认框里再点「确认暴露（公网）」才真正请求。绝不未经确认连公网。
 */
async function exposeOrca(): Promise<void> {
  const port = Number(read(exposePort))
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    say('先填入合法的公网端口（1..65535），且要与配对地址端口一致', 'error')
    return
  }
  set(exposeBusy, true)
  set(busy, 'exposeOrca')
  try {
    const result = await plugin.request('nps.exposeOrca', { serverPort: port }, { timeoutMs: 60000 })
    say(result.message, result.ok ? 'info' : 'error')
    set(confirmExpose, false)
    await refresh(true)
  } catch (error) {
    say(`暴露失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    set(exposeBusy, false)
    set(busy, '')
  }
}

/** 第一步：只是展开确认框（不请求）。 */
function askExpose(): void {
  const port = Number(read(exposePort))
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    say('先填入合法的公网端口（1..65535），且要与配对地址端口一致', 'error')
    return
  }
  set(confirmExpose, true)
}

/** 生成配对链接：只有主人点「生成配对链接」→ 两步确认后才调用；不落盘、不写日志。 */
async function generatePairing(): Promise<void> {
  set(busy, 'pairing')
  set(pairing, null)
  set(pairingReveal, false)
  set(view, 'pairing')
  set(confirmPairing, false)
  try {
    const result = await plugin.request('nps.generatePairing', undefined, { timeoutMs: 45000 })
    set(pairing, result)
    if (!result.ok) say(result.message, 'error')
  } catch (error) {
    say(`生成失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    set(busy, '')
  }
}

/** 第一步：进入配对页并展开确认（不请求）。 */
function askPairing(): void {
  set(pairing, null)
  set(pairingReveal, false)
  set(view, 'pairing')
  set(confirmPairing, true)
}

function leavePairing(): void {
  set(pairing, null)
  set(pairingReveal, false)
  set(confirmPairing, false)
  set(view, 'main')
}

function openMobile(): void {
  set(connectPreview, null)
  set(connectReveal, false)
  set(confirmConnect, false)
  set(devices, null)
  set(devicesRevokeHint, '')
  set(view, 'mobile')
}

function leaveMobile(): void {
  // 离开视图即清除内存中的 offer 与设备列表（不落 storage、不进快照）。
  set(connectPreview, null)
  set(connectReveal, false)
  set(confirmConnect, false)
  set(devices, null)
  set(devicesRevokeHint, '')
  set(view, 'main')
}

function askConnect(): void {
  set(connectPreview, null)
  set(connectReveal, false)
  set(confirmConnect, true)
}

async function generateConnect(): Promise<void> {
  set(busy, 'connect')
  set(connectPreview, null)
  set(connectReveal, false)
  set(confirmConnect, false)
  try {
    const result = await plugin.request('nps.orcaConnectPreview', undefined, { timeoutMs: 45000 })
    set(connectPreview, result)
    if (!result.ok) say(result.message, 'error')
  } catch (error) {
    say(`生成连接入口失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    set(busy, '')
  }
}

async function loadDevices(): Promise<void> {
  set(busy, 'devices')
  try {
    const result = await plugin.request('nps.orcaDevices', undefined, { timeoutMs: 25000 })
    set(devices, result.devices)
    set(devicesRevokeHint(result.revokeHint))
    say(result.message, result.ok ? 'info' : 'error')
  } catch (error) {
    say(`读取已配对设备失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    set(busy, '')
  }
}

function setDevicesRevokeHint(value: string): void {
  set(devicesRevokeHint, value)
}

function openNewShortcut(): void {
  set(shortcutFormId, '')
  set(shortcutTitle, '')
  set(shortcutUrl, '')
  set(shortcutDescription, '')
  set(shortcutFormOpen, true)
}

async function openEditShortcut(row: ShortcutRow): Promise<void> {
  set(busy, `editShortcut:${row.id}`)
  try {
    const result = await plugin.request('nps.getShortcutUrl', { id: row.id, forEdit: true })
    if (!result.ok) {
      say(result.message, 'error')
      return
    }
    set(shortcutFormId, row.id)
    set(shortcutTitle, row.title)
    set(shortcutUrl, result.url)
    set(shortcutDescription, row.description)
    set(shortcutFormOpen, true)
  } catch (error) {
    say(`读取快捷入口失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    set(busy, '')
  }
}

function cancelShortcutForm(): void {
  set(shortcutFormOpen, false)
  set(shortcutFormId, '')
  set(shortcutTitle, '')
  set(shortcutUrl, '')
  set(shortcutDescription, '')
}

async function submitShortcut(): Promise<void> {
  set(busy, 'saveShortcut')
  try {
    const id = read(shortcutFormId).trim()
    const result = await plugin.request('nps.saveShortcut', {
      ...(id ? { id } : {}),
      title: read(shortcutTitle).trim(),
      url: read(shortcutUrl).trim(),
      description: read(shortcutDescription).trim()
    })
    say(result.message, result.ok ? 'info' : 'error')
    if (result.ok) {
      cancelShortcutForm()
      await refresh(false)
    }
  } catch (error) {
    say(`保存快捷入口失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    set(busy, '')
  }
}

async function deleteShortcut(row: ShortcutRow): Promise<void> {
  set(busy, `deleteShortcut:${row.id}`)
  try {
    const result = await plugin.request('nps.deleteShortcut', { id: row.id })
    say(result.message, result.ok ? 'info' : 'error')
    await refresh(false)
  } finally {
    set(busy, '')
  }
}

async function toggleShortcut(row: ShortcutRow, enabled: boolean): Promise<void> {
  set(busy, `toggleShortcut:${row.id}`)
  try {
    const result = await plugin.request('nps.toggleShortcut', { id: row.id, enabled })
    say(result.message, result.ok ? 'info' : 'error')
    await refresh(false)
  } finally {
    set(busy, '')
  }
}

async function moveShortcut(row: ShortcutRow, direction: 'up' | 'down'): Promise<void> {
  set(busy, `moveShortcut:${row.id}`)
  try {
    const result = await plugin.request('nps.moveShortcut', { id: row.id, direction })
    say(result.message, result.ok ? 'info' : 'error')
    await refresh(false)
  } finally {
    set(busy, '')
  }
}

async function openShortcut(row: ShortcutRow): Promise<void> {
  set(busy, `openShortcut:${row.id}`)
  try {
    const result = await plugin.request('nps.getShortcutUrl', { id: row.id })
    if (!result.ok || !result.url) {
      say(result.message || '无法取回快捷入口链接', 'error')
      return
    }
    const opened = await shell.openExternal(result.url)
    if (opened.opened) say(`已在默认浏览器打开「${row.title}」`)
    else say(opened.reason === 'cancelled' ? '已取消打开快捷入口' : '当前环境无法打开外部浏览器（需 Orca 桌面端点击手势）', 'error')
  } catch (error) {
    say(`打开快捷入口失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    set(busy, '')
  }
}

/** 从 DSH 配置导入：两步确认，确认后才请求；返回摘要不含 vkey。 */
async function importLegacy(): Promise<void> {
  set(busy, 'importLegacy')
  try {
    const result = await plugin.request('nps.importLegacy', undefined, { timeoutMs: 20000 })
    set(importResult, result)
    say(result.message, result.ok ? 'info' : 'error')
    set(confirmImport, false)
    await refresh(false)
  } catch (error) {
    say(`导入失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    set(busy, '')
  }
}

/** 停止 DSH 遗留 npc：两步确认，确认后才请求。 */
async function stopLegacyNpc(): Promise<void> {
  set(busy, 'stopLegacyNpc')
  try {
    const result = await plugin.request('nps.stopLegacyNpc', undefined, { timeoutMs: 15000 })
    say(result.message, result.ok ? 'info' : 'error')
    set(confirmStopLegacy, false)
    await refresh(false)
  } catch (error) {
    say(`停止遗留 npc 失败：${error instanceof Error ? error.message : String(error)}`, 'error')
  } finally {
    set(busy, '')
  }
}

async function copy(text: string, label: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(text)
    say(`已复制${label}`)
  } catch {
    say('复制失败：请手动选中文本复制', 'error')
  }
}

export function setup(ctx: PanelContext): void {
  ctx.subscriptions.push(
    plugin.on('nps.snapshot', (next) => {
      set(snapshot, next)
      if (next.error) say(next.error, 'error')
    })
  )
  void refresh(true)
}

// ── 子视图 ──────────────────────────────────────────────────────────────────

function SettingsSummary(): OrcaNode {
  const settings = read(snapshot).settings
  return (
    <Collapsible title="连接设置（域名 / 端口 / npc 路径）">
      <Stack gap="xs">
        <Text size="xs" muted>
          这些都可在 Orca「设置 → 插件 → Orca 远程控制中心」里改：
        </Text>
        <Text size="xs">NPS 域名：{settings.npsDomain}</Text>
        <Text size="xs">bridge 端口：{settings.bridgePort}</Text>
        <Text size="xs">npc 路径：{settings.npcPath || '（未设置）'}</Text>
        <Text size="xs">本机 Orca 端口：{settings.orcaLocalPort}</Text>
        <Text size="xs">orca CLI：{settings.orcaBinary || '（用 ORCA_CLI_COMMAND 或 PATH 里的 orca）'}</Text>
        <Text size="xs">旧 DSH 配置：{settings.legacyConfigPath || '（未设置）'}</Text>
      </Stack>
    </Collapsible>
  )
}

function OverviewCard(): OrcaNode {
  const snap = read(snapshot)
  const npc = snap.npc
  const shortcuts = snap.shortcuts ?? []
  return (
    <Card title="服务概览">
      <Stack gap="xs">
        <Row gap="xs" align="center" wrap>
          <Badge tone={npcTone(npc.state)}>npc：{npc.stateLabel}</Badge>
          <Badge tone={snap.hasVkey ? 'success' : 'warning'}>{snap.hasVkey ? 'vkey 已保存' : '未保存 vkey'}</Badge>
          <Badge tone={snap.orcaLocalReachable ? 'success' : 'warning'}>
            本机 Orca {snap.settings.orcaLocalPort}：{snap.orcaLocalReachable ? '可达' : '未探测/不可达'}
          </Badge>
          <Badge tone="accent">runtime 配对</Badge>
        </Row>
        <Text size="xs" muted>
          本机 Orca：127.0.0.1:{snap.settings.orcaLocalPort}；公网入口：
          {snap.orcaRemoteAddress || '（尚未建立 orca-self 隧道）'}
        </Text>
        <Text size="xs" muted>
          手机 / 网页控制复用 Orca 原生 runtime pairing 与 Web 客户端；本插件不另起 HTTP 服务（无 7711/7712 控制台）、不生成动态二维码。快捷入口 {shortcuts.length} 个。
        </Text>
        <Text size="xs" muted>
          能力边界：HTTP API 宿主 {snap.capabilities?.httpApiHost ? '可用' : '不可用'}；动态二维码组件 {snap.capabilities?.dynamicQrImage ? '可用' : '不可用'}；外部打开 {snap.capabilities?.externalOpen ? '可用（桌面端点击并经宿主同意）' : '不可用'}。
        </Text>
      </Stack>
    </Card>
  )
}

function MobileAccessCard(): OrcaNode {
  const snap = read(snapshot)
  return (
    <Card
      title="手机 / 网页访问 Orca"
      description="通过 Orca 原生 runtime pairing，让手机或电脑浏览器进入 Orca 原生 Web 客户端，查看并控制这台远程 Orca；本插件只负责隧道、配对入口与状态。"
    >
      <Stack gap="sm">
        <Row gap="xs" align="center" wrap>
          <Badge tone={snap.orcaRemoteAddress ? 'success' : 'neutral'}>
            {snap.orcaRemoteAddress ? `公网入口：${snap.orcaRemoteAddress}` : '尚未建立 orca-self 隧道'}
          </Badge>
          <Badge tone="accent">runtime 配对</Badge>
        </Row>
        <Text size="xs" muted>
          不复制 DSH 的会话协议；不启动插件自己的 HTTP 服务。链接含能力凭据，只在两步确认后按需生成并默认遮住。原生 Orca Mobile App 的二维码请用 Orca 自己的配对界面（或终端 `orca pair --mobile`）。
        </Text>
        <Row gap="xs" wrap>
          <Button size="sm" icon="link" onPress={() => openMobile()}>
            手机 / 网页连接
          </Button>
        </Row>
      </Stack>
    </Card>
  )
}

function VkeyCard(): OrcaNode {
  const snap = read(snapshot)
  if (snap.hasVkey) {
    return (
      <Card title="客户端密钥（vkey）">
        <Stack gap="xs">
          <Row gap="xs" align="center">
            <Badge tone="success">已保存</Badge>
            <Text size="xs" muted>存在加密 secrets 里，不回显、不进日志、不进普通 storage</Text>
          </Row>
          <Row gap="xs">
            <Button size="sm" variant="ghost" tone="danger" disabled={read(busy) === 'clearVkey'} onPress={() => void clearVkey()}>
              清除 vkey
            </Button>
          </Row>
        </Stack>
      </Card>
    )
  }
  return (
    <Card title="设置客户端密钥（vkey）" description="填入该客户端在 NPS 服务端条目的「验证密钥」。只存进本插件加密 secrets，不落仓库、不回显。">
      <Stack gap="sm">
        <Input
          label="客户端 vkey"
          type="password"
          placeholder="粘贴 vkey…"
          value={read(vkeyInput)}
          onChange={(value) => set(vkeyInput, value)}
          onSubmit={() => void saveVkey()}
        />
        <Button size="sm" disabled={read(busy) === 'saveVkey'} onPress={() => void saveVkey()}>
          {read(busy) === 'saveVkey' ? '保存中…' : '保存 vkey'}
        </Button>
      </Stack>
    </Card>
  )
}

function NpcCard(): OrcaNode {
  const npc = read(snapshot).npc
  const running = npc.state !== 'stopped' && npc.state !== 'failed'
  return (
    <Card title="npc 进程">
      <Stack gap="xs">
        <Row gap="xs" align="center" wrap>
          <Badge tone={npcTone(npc.state)}>{npc.stateLabel}</Badge>
          {npc.pid ? <Text size="xs" muted>pid {npc.pid}</Text> : null}
          {npc.retries ? <Text size="xs" tone="warning">重连 {npc.retries} 次</Text> : null}
        </Row>
        {npc.lastError ? <Text size="xs" tone="danger">{npc.lastError}</Text> : null}
        <Text size="xs" muted>运行中隧道：{npc.activeTunnelIds.length ? npc.activeTunnelIds.join('、') : '（无）'}</Text>
        <Row gap="xs" wrap>
          <Button size="sm" icon="play" disabled={read(busy) === 'startNpc'} onPress={() => void startNpc()}>
            启动 / 重启 npc
          </Button>
          <Button size="sm" variant="ghost" icon="stop" disabled={!running || read(busy) === 'stopNpc'} onPress={() => void stopNpc()}>
            停止 npc
          </Button>
          <Button size="sm" variant="ghost" icon="refresh" onPress={() => void refresh(true)}>
            刷新状态
          </Button>
        </Row>
        {npc.logs.length ? (
          <Collapsible title="最近日志（vkey 已脱敏）">
            <Textarea label="npc 日志" labelHidden rows={12} value={npc.logs.join('\n')} />
          </Collapsible>
        ) : null}
      </Stack>
    </Card>
  )
}

function TunnelRowCard(props: { row: TunnelRow }): OrcaNode {
  const row = props.row
  return (
    <Card>
      <Stack gap="xs">
        <Row justify="between" align="center" gap="xs" wrap>
          <Row gap="xs" align="center" wrap>
            <Text weight="semibold">{row.name}</Text>
            {row.active ? <Badge tone="success">运行中</Badge> : row.enabled ? <Badge tone="neutral">已启用</Badge> : <Badge tone="warning">已停用</Badge>}
            <Badge tone="accent">TCP</Badge>
            {row.localReachable ? <Badge tone="success">本地可达</Badge> : <Badge>本地未探测</Badge>}
          </Row>
          <Text size="xs" muted>{row.id}</Text>
        </Row>
        <Text size="xs" muted>
          {row.localHost}:{row.localPort} → 公网 {row.remoteAddress}
        </Text>
        <Row gap="xs" wrap>
          <Switch
            label="启用"
            checked={row.enabled}
            disabled={read(busy) === `toggle:${row.id}`}
            onChange={(checked) => void toggleTunnel(row, checked)}
          />
          <Button size="sm" variant="ghost" icon="edit" onPress={() => openEditTunnel(row)}>
            编辑
          </Button>
          <Button size="sm" variant="ghost" tone="danger" icon="delete" disabled={read(busy) === `delete:${row.id}`} onPress={() => void deleteTunnel(row)}>
            删除
          </Button>
        </Row>
      </Stack>
    </Card>
  )
}

function TunnelForm(): OrcaNode {
  const editing = Boolean(read(formId))
  return (
    <Stack gap="md">
      <Row justify="between" align="center">
        <Heading level={2}>{editing ? '编辑隧道' : '新建隧道'}</Heading>
        <Button size="sm" variant="ghost" onPress={() => set(view, 'main')}>返回</Button>
      </Row>
      <Card>
        <Stack gap="sm">
          <Input label="名称" placeholder="例如：DSH 网页 / 本机 Orca" value={read(formName)} onChange={(value) => set(formName, value)} />
          <Input label="本地地址" placeholder="127.0.0.1" value={read(formLocalHost)} onChange={(value) => set(formLocalHost, value)} />
          <Input label="本地端口" placeholder="例如：6768" value={read(formLocalPort)} onChange={(value) => set(formLocalPort, value)} />
          <Input label="公网端口（服务端端口）" placeholder="例如：17678" value={read(formServerPort)} onChange={(value) => set(formServerPort, value)} />
          <Text size="xs" muted>
            公网端口 = NPS 服务端该隧道对外监听的端口，全网唯一；与「一键暴露」和「配对地址」用的端口要一致。
          </Text>
          <Button disabled={read(busy) === 'saveTunnel'} onPress={() => void submitTunnel()}>
            {read(busy) === 'saveTunnel' ? '保存中…' : editing ? '保存修改' : '新增隧道'}
          </Button>
        </Stack>
      </Card>
    </Stack>
  )
}

function ExposeCard(): OrcaNode {
  const snap = read(snapshot)
  const confirming = read(confirmExpose)
  return (
    <Card
      title="一键暴露本机 Orca"
      description="把本机 Orca 端口（默认 127.0.0.1:6768）通过 NPS 暴露出去，绝不改 Orca 服务配置。之后生成配对链接即可接入。"
    >
      <Stack gap="sm">
        <Callout tone="warning" title="公网暴露风险">
          暴露后，任何拿到配对链接的人都能控制这台远程 Orca。关闭隧道 ≠ 撤销已配对设备。
        </Callout>
        <Row gap="xs" align="center" wrap>
          <Text size="xs" muted>本机 Orca：127.0.0.1:{snap.settings.orcaLocalPort}</Text>
          <Badge tone={snap.orcaLocalReachable ? 'success' : 'warning'}>{snap.orcaLocalReachable ? '本地可达' : '本地未探测/不可达'}</Badge>
        </Row>
        <Input label="公网端口" placeholder="例如：17678（与配对地址端口一致）" value={read(exposePort)} onChange={(value) => setExposePort(value)} />
        {snap.orcaRemoteAddress ? <Text size="xs" muted>当前公网地址：{snap.orcaRemoteAddress}</Text> : null}
        {confirming ? (
          <Callout tone="danger" title="确认暴露到公网？">
            <Stack gap="xs">
              <Text size="xs">
                点「确认暴露」会真正启动并连接公网 NPS，把 127.0.0.1:{snap.settings.orcaLocalPort} 暴露到公网端口 {read(exposePort) || '?'}；任何拿到配对链接的人都能控制这台远程 Orca。
              </Text>
              <Row gap="xs">
                <Button size="sm" tone="danger" disabled={read(exposeBusy)} onPress={() => void exposeOrca()}>
                  {read(exposeBusy) ? '暴露中…' : '确认暴露（公网）'}
                </Button>
                <Button size="sm" variant="ghost" disabled={read(exposeBusy)} onPress={() => set(confirmExpose, false)}>
                  取消
                </Button>
              </Row>
            </Stack>
          </Callout>
        ) : (
          <Row gap="xs" wrap>
            <Button size="sm" icon="rocket" tone="danger" disabled={read(exposeBusy)} onPress={() => askExpose()}>
              一键暴露本机 Orca
            </Button>
            <Button size="sm" variant="outline" icon="link" disabled={read(busy) === 'pairing'} onPress={() => askPairing()}>
              生成配对链接
            </Button>
          </Row>
        )}
      </Stack>
    </Card>
  )
}

/** 让 exposePort 走 atom；单独包一层避免在 render 时 set。 */
function setExposePort(value: string): void {
  set(exposePort, value)
}

function PairingView(): OrcaNode {
  const info = read(pairing)
  const confirming = read(confirmPairing)
  return (
    <Stack gap="md">
      <Row justify="between" align="center">
        <Heading level={2}>配对链接</Heading>
        <Button size="sm" variant="ghost" onPress={() => leavePairing()}>返回</Button>
      </Row>
      {confirming && !info ? (
        <Card title="确认生成配对链接">
          <Stack gap="sm">
            <Callout tone="warning" title="能力凭据">
              生成的配对链接含控制这台远程 Orca 的能力凭据，任何人拿到即可控制它。关闭隧道 ≠ 撤销已配对设备。
            </Callout>
            <Text size="xs" muted>
              用 orca pair devices 查看已配对设备，orca pair revoke &lt;id&gt; 撤销。
            </Text>
            <Row gap="xs">
              <Button size="sm" tone="danger" disabled={read(busy) === 'pairing'} onPress={() => void generatePairing()}>
                {read(busy) === 'pairing' ? '生成中…' : '确认生成'}
              </Button>
              <Button size="sm" variant="ghost" onPress={() => leavePairing()}>
                取消
              </Button>
            </Row>
          </Stack>
        </Card>
      ) : null}
      {read(busy) === 'pairing' ? <Spinner label="生成中" /> : null}
      {info && !info.ok ? <Callout tone="danger" title="生成失败">{info.message}</Callout> : null}
      {info && info.ok ? (
        <Card title="远程 Orca 配对">
          <Stack gap="xs">
            <Callout tone="warning" title="能力凭据">
              下面链接含配对能力凭据，任何人拿到即可控制远程 Orca，请勿外传。
            </Callout>
            <Text size="xs" muted>地址（与 --address 一致）：{info.address}</Text>
            <Separator />
            <Text size="xs" muted>配对链接</Text>
            <Row gap="xs" align="center" wrap>
              <Code>{read(pairingReveal) ? info.pairingUrl : '•'.repeat(24)}</Code>
              <Button size="sm" variant="ghost" onPress={() => set(pairingReveal, !read(pairingReveal))}>
                {read(pairingReveal) ? '隐藏' : '显示'}
              </Button>
              <IconButton icon="copy" label="复制配对链接" size="sm" onPress={() => void copy(info.pairingUrl, '配对链接')} />
            </Row>
            {info.webClientUrl ? (
              <>
                <Text size="xs" muted>网页链接</Text>
                <Row gap="xs" align="center" wrap>
                  <Code>{read(pairingReveal) ? info.webClientUrl : '•'.repeat(24)}</Code>
                  <IconButton icon="copy" label="复制网页链接" size="sm" onPress={() => void copy(info.webClientUrl, '网页链接')} />
                </Row>
              </>
            ) : null}
            {info.endpoint ? <Text size="xs" muted>endpoint：{info.endpoint}</Text> : null}
            <Separator />
            <Text size="xs" muted>{info.revokeHint}</Text>
          </Stack>
        </Card>
      ) : null}
    </Stack>
  )
}

function MobileView(): OrcaNode {
  const preview = read(connectPreview)
  const confirming = read(confirmConnect)
  const revealed = read(connectReveal)
  const deviceList = read(devices)
  const devicesBusy = read(busy) === 'devices'
  return (
    <Stack gap="md">
      <Row justify="between" align="center">
        <Heading level={2}>手机 / 网页连接</Heading>
        <Button size="sm" variant="ghost" onPress={() => leaveMobile()}>返回</Button>
      </Row>
      <Callout tone="accent" title="复用 Orca 原生 runtime 配对（不是 DSH 会话协议）">
        <Stack gap="xs">
          <Text size="xs">
            本插件不启动自己的 HTTP 服务，也不复制 DSH 的 access-token / cookie 控制台；手机或电脑浏览器打开 Orca 原生 Web 客户端，即可查看并控制这台远程 Orca。
          </Text>
          <Text size="xs" muted>
            手机端连接二维码：当前宿主 components 组件不能渲染动态二维码 / 动态图片，本插件也不会把配对凭据发到外部二维码网站；原生 Orca Mobile App 请使用 Orca 自己的配对界面（或在终端运行 `orca pair --mobile`）扫码。这里提供两步确认后生成的 runtime 配对链接与网页链接。
          </Text>
        </Stack>
      </Callout>

      <Card title="连接入口（runtime 配对）">
        <Stack gap="sm">
          {confirming && !preview ? (
            <Callout tone="warning" title="确认生成连接入口？">
              <Stack gap="xs">
                <Text size="xs">
                  将调用本机 `orca pair --address ... --json` 生成 runtime 配对链接与网页链接；链接含控制这台远程 Orca 的能力凭据，任何人拿到即可控制它。关闭隧道 ≠ 撤销已配对设备。
                </Text>
                <Row gap="xs">
                  <Button size="sm" tone="danger" disabled={read(busy) === 'connect'} onPress={() => void generateConnect()}>
                    {read(busy) === 'connect' ? '生成中…' : '确认生成连接'}
                  </Button>
                  <Button size="sm" variant="ghost" disabled={read(busy) === 'connect'} onPress={() => set(confirmConnect, false)}>
                    取消
                  </Button>
                </Row>
              </Stack>
            </Callout>
          ) : (
            <Row gap="xs" wrap>
              <Button size="sm" icon="link" disabled={read(busy) === 'connect'} onPress={() => askConnect()}>
                生成手机 / 网页连接
              </Button>
            </Row>
          )}
          {read(busy) === 'connect' ? <Spinner label="生成中" /> : null}
          {preview && !preview.ok ? <Callout tone="danger" title="生成失败">{preview.message}</Callout> : null}
          {preview && preview.ok ? (
            <Stack gap="xs">
              <Callout tone="warning" title="能力凭据">
                下面链接含配对能力凭据，任何人拿到即可控制远程 Orca，请勿外传；离开本页即从内存清除。
              </Callout>
              <Text size="xs" muted>访问范围：{preview.scope}（Orca runtime）；地址：{preview.address}</Text>
              <Separator />
              <Text size="xs" muted>配对链接（orca://pair?…）</Text>
              <Row gap="xs" align="center" wrap>
                <Code>{revealed ? preview.pairingUrl : '•'.repeat(24)}</Code>
                <Button size="sm" variant="ghost" onPress={() => set(connectReveal, !read(connectReveal))}>
                  {revealed ? '隐藏' : '显示'}
                </Button>
                <IconButton icon="copy" label="复制连接配对链接" size="sm" onPress={() => void copy(preview.pairingUrl, '连接配对链接')} />
              </Row>
              <Text size="xs" muted>网页链接（Orca 原生 Web 客户端）</Text>
              <Row gap="xs" align="center" wrap>
                <Code>{revealed ? preview.webClientUrl : '•'.repeat(24)}</Code>
                <IconButton icon="copy" label="复制连接网页链接" size="sm" onPress={() => void copy(preview.webClientUrl, '连接网页链接')} />
                <Button
                  size="sm"
                  variant="outline"
                  icon="open-external"
                  onPress={() => {
                    void shell.openExternal(preview.webClientUrl).then((opened) => {
                      say(
                        opened.opened ? '已在默认浏览器打开远程 Orca 网页客户端。' : '打开被取消或当前环境不支持，可复制网页链接手动打开。',
                        opened.opened ? 'info' : 'error'
                      )
                    })
                  }}
                >
                  在浏览器打开
                </Button>
              </Row>
              {preview.endpoint ? <Text size="xs" muted>endpoint：{preview.endpoint}</Text> : null}
              <Separator />
              <Text size="xs" muted>{preview.appHint}</Text>
              <Text size="xs" muted>{preview.revokeHint}</Text>
            </Stack>
          ) : null}
        </Stack>
      </Card>

      <Card
        title="已配对设备（只读）"
        description="按需调用本机 orca pair devices --json 查看已配对设备（只读元数据）；不存储、不进快照。"
      >
        <Stack gap="sm">
          <Row gap="xs" wrap>
            <Button size="sm" variant="outline" icon="refresh" disabled={devicesBusy} onPress={() => void loadDevices()}>
              {devicesBusy ? '读取中…' : '查看已配对设备'}
            </Button>
          </Row>
          {deviceList !== null ? (
            deviceList.length === 0 ? (
              <Text size="xs" muted>当前没有已配对设备。</Text>
            ) : (
              <Stack gap="xs">
                {deviceList.map((device) => (
                  <Card key={device.deviceId}>
                    <Stack gap="xs">
                      <Row gap="xs" align="center" wrap>
                        <Text size="xs" weight="semibold">{device.name}</Text>
                        <Badge tone={device.scope === 'mobile' ? 'accent' : 'neutral'}>{device.scope}</Badge>
                      </Row>
                      <Text size="xs" muted>设备 ID：{device.deviceId}</Text>
                      <Text size="xs" muted>
                        配对时间：{formatTime(device.pairedAt)}；最近活动：{formatTime(device.lastSeenAt)}
                      </Text>
                    </Stack>
                  </Card>
                ))}
              </Stack>
            )
          ) : null}
          <Text size="xs" muted>
            {read(devicesRevokeHint) || '关闭隧道 ≠ 撤销已有配对设备：用 `orca pair devices` 查看，`orca pair revoke <设备ID>` 撤销；本面板不提供一键撤销，避免误触。'}
          </Text>
        </Stack>
      </Card>
    </Stack>
  )
}

function ShortcutsCard(): OrcaNode {
  const snap = read(snapshot)
  const shortcuts = snap.shortcuts ?? []
  const formOpen = read(shortcutFormOpen)
  const editing = Boolean(read(shortcutFormId))
  return (
    <Card
      title="快捷入口"
      description="保存普通 http(s) 网页捷径（不带任何能力凭据），在首页一键打开。打开需点击手势，由 Orca 宿主征得同意；列表只显示域名。"
    >
      <Stack gap="sm">
        {formOpen ? (
          <Card title={editing ? '编辑快捷入口' : '添加快捷入口'}>
            <Stack gap="sm">
              <Input label="快捷入口名称" placeholder="例如：DSH 控制台 / 本机服务" value={read(shortcutTitle)} onChange={(value) => setShortcutTitle(value)} />
              <Input label="快捷入口链接" placeholder="https://example.com/path" value={read(shortcutUrl)} onChange={(value) => setShortcutUrl(value)} />
              <Input label="快捷入口说明" placeholder="可选" value={read(shortcutDescription)} onChange={(value) => setShortcutDescription(value)} />
              <Text size="xs" muted>
                拒绝 userinfo、# 片段、疑似 token/secret/pairing 参数与 orca://pair 链接；完整链接不进入自动快照。
              </Text>
              <Row gap="xs" wrap>
                <Button size="sm" disabled={read(busy) === 'saveShortcut'} onPress={() => void submitShortcut()}>
                  {read(busy) === 'saveShortcut' ? '保存中…' : '保存快捷入口'}
                </Button>
                <Button size="sm" variant="ghost" disabled={read(busy) === 'saveShortcut'} onPress={() => cancelShortcutForm()}>
                  取消
                </Button>
              </Row>
            </Stack>
          </Card>
        ) : null}
        {shortcuts.length === 0 ? (
          <Text size="xs" muted>还没有快捷入口。</Text>
        ) : (
          <Stack gap="xs">
            {shortcuts.map((row, index) => (
              <Card key={row.id}>
                <Stack gap="xs">
                  <Row justify="between" align="center" gap="xs" wrap>
                    <Row gap="xs" align="center" wrap>
                      <Text size="xs" weight="semibold">{row.title}</Text>
                      {row.enabled ? <Badge tone="success">已启用</Badge> : <Badge tone="warning">已停用</Badge>}
                    </Row>
                    <Text size="xs" muted>{row.origin}</Text>
                  </Row>
                  {row.description ? <Text size="xs" muted>{row.description}</Text> : null}
                  <Row gap="xs" wrap>
                    <Button
                      size="sm"
                      icon="open-external"
                      disabled={!row.enabled || read(busy) === `openShortcut:${row.id}`}
                      onPress={() => void openShortcut(row)}
                    >
                      打开入口
                    </Button>
                    <Switch
                      label="启用入口"
                      checked={row.enabled}
                      disabled={read(busy) === `toggleShortcut:${row.id}`}
                      onChange={(checked) => void toggleShortcut(row, checked)}
                    />
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={index === 0 || read(busy) === `moveShortcut:${row.id}`}
                      onPress={() => void moveShortcut(row, 'up')}
                    >
                      上移入口
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={index === shortcuts.length - 1 || read(busy) === `moveShortcut:${row.id}`}
                      onPress={() => void moveShortcut(row, 'down')}
                    >
                      下移入口
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      icon="edit"
                      disabled={read(busy) === `editShortcut:${row.id}`}
                      onPress={() => void openEditShortcut(row)}
                    >
                      编辑入口
                    </Button>
                    <Button
                      size="sm"
                      variant="ghost"
                      tone="danger"
                      icon="delete"
                      disabled={read(busy) === `deleteShortcut:${row.id}`}
                      onPress={() => void deleteShortcut(row)}
                    >
                      删除入口
                    </Button>
                  </Row>
                </Stack>
              </Card>
            ))}
          </Stack>
        )}
        {!formOpen ? (
          <Row gap="xs" wrap>
            <Button size="sm" icon="add" onPress={() => openNewShortcut()}>
              添加快捷入口
            </Button>
          </Row>
        ) : null}
      </Stack>
    </Card>
  )
}

function setShortcutTitle(value: string): void {
  set(shortcutTitle, value)
}

function setShortcutUrl(value: string): void {
  set(shortcutUrl, value)
}

function setShortcutDescription(value: string): void {
  set(shortcutDescription, value)
}

function LegacyNpcCard(): OrcaNode {
  const legacy = read(snapshot).legacyNpc
  if (!legacy.present) return null
  const confirming = read(confirmStopLegacy)
  return (
    <Callout tone="warning" title="检测到 DSH 遗留 npc 还在运行">
      <Stack gap="xs">
        <Text size="xs">
          检测到 DSH 遗留 npc（pid {legacy.pids.join('、')}）还在用同一 vkey：两个 npc 同时在线会互相顶下线、隧道反复断线。建议只保留 Orca 插件这一个 npc。
        </Text>
        {legacy.hint ? <Text size="xs" muted>{legacy.hint}</Text> : null}
        {confirming ? (
          <Callout tone="danger" title="确认停止遗留 npc？">
            <Stack gap="xs">
              <Text size="xs">
                只会对匹配到的 DSH 遗留 npc（pid {legacy.pids.join('、')}）发 SIGTERM（超时再 SIGKILL），不会动本插件自己的 npc 或其它进程，也不会修改 DSH 的任何文件。
              </Text>
              <Row gap="xs">
                <Button size="sm" tone="danger" disabled={read(busy) === 'stopLegacyNpc'} onPress={() => void stopLegacyNpc()}>
                  {read(busy) === 'stopLegacyNpc' ? '停止中…' : '确认停止遗留 npc'}
                </Button>
                <Button size="sm" variant="ghost" disabled={read(busy) === 'stopLegacyNpc'} onPress={() => set(confirmStopLegacy, false)}>
                  取消
                </Button>
              </Row>
            </Stack>
          </Callout>
        ) : (
          <Row gap="xs" wrap>
            <Button size="sm" tone="danger" icon="stop" onPress={() => set(confirmStopLegacy, true)}>
              停止遗留 npc
            </Button>
            <Button size="sm" variant="ghost" icon="refresh" onPress={() => void refresh(false)}>
              重新检测
            </Button>
          </Row>
        )}
      </Stack>
    </Callout>
  )
}

function LegacyImportCard(): OrcaNode {
  const snap = read(snapshot)
  const confirming = read(confirmImport)
  const result = read(importResult)
  return (
    <Card
      title="从 DSH 配置导入（迁移用）"
      description="把手头旧 DSH nps-manager 的 vkey 和隧道一次性导入到本插件。只在点击确认后读取一次，不改动 DSH 目录里的任何文件。"
    >
      <Stack gap="sm">
        <Text size="xs" muted>读取路径：{snap.settings.legacyConfigPath || '（未配置）'}</Text>
        <Callout tone="accent" title="导入内容与安全说明">
          vkey 只写入本插件加密 secrets，不回显、不进日志、不进普通 storage；隧道以「已停用」状态导入，确认无误后再逐个启用；已存在的 serverPort/id（含 orca-self）会跳过，不覆盖已有配置。
        </Callout>
        {confirming ? (
          <Callout tone="warning" title="确认从 DSH 配置导入？">
            <Stack gap="xs">
              <Text size="xs">
                将读取上述 DSH config.json：保存其中 vkey 到加密 secrets，并导入其中的隧道（默认停用）。导入后若要只保留本插件这一个 npc，请先用上方「停止遗留 npc」停掉 DSH npc，否则同一 vkey 两个 npc 会互相顶下线。
              </Text>
              <Row gap="xs">
                <Button size="sm" disabled={read(busy) === 'importLegacy'} onPress={() => void importLegacy()}>
                  {read(busy) === 'importLegacy' ? '导入中…' : '确认导入 DSH 配置'}
                </Button>
                <Button size="sm" variant="ghost" disabled={read(busy) === 'importLegacy'} onPress={() => set(confirmImport, false)}>
                  取消
                </Button>
              </Row>
            </Stack>
          </Callout>
        ) : (
          <Row gap="xs" wrap>
            <Button size="sm" icon="download" disabled={read(busy) === 'importLegacy'} onPress={() => set(confirmImport, true)}>
              从 DSH 配置导入
            </Button>
          </Row>
        )}
        {result ? (
          <Stack gap="xs">
            <Separator />
            <Text size="xs" tone={result.ok ? 'neutral' : 'danger'}>{result.message}</Text>
            <Text size="xs" muted>
              摘要：vkey {result.vkeySaved ? '已保存（不回显）' : '未保存'}；新增 {result.imported} 条、跳过已存在 {result.skipped} 条、跳过非法 {result.skippedInvalid} 条。
            </Text>
            {result.legacyNpsServer || result.legacyBridgePort !== null ? (
              <Text size="xs" tone={result.domainMatches && result.bridgePortMatches ? 'neutral' : 'warning'}>
                DSH 服务端：{result.legacyNpsServer || '（未配置）'}:{result.legacyBridgePort ?? '（未配置）'}；当前设置：{result.currentNpsDomain}:{result.currentBridgePort}
                {result.domainMatches && result.bridgePortMatches ? '（一致）' : '（不一致，请到设置里核对 npsDomain / bridgePort）'}
              </Text>
            ) : null}
            {result.importedTunnelIds.length ? (
              <Text size="xs" muted>已导入（停用）：{result.importedTunnelIds.join('、')}</Text>
            ) : null}
            {result.skippedTunnelIds.length ? (
              <Text size="xs" muted>已跳过：{result.skippedTunnelIds.join('、')}</Text>
            ) : null}
          </Stack>
        ) : null}
      </Stack>
    </Card>
  )
}

function MainView(): OrcaNode {
  const snap = read(snapshot)
  if (isLoading()) {
    return (
      <Stack gap="sm" align="start">
        <Heading level={1}>Orca 远程控制中心</Heading>
        <Spinner label="加载中" />
      </Stack>
    )
  }
  return (
    <Stack gap="md">
      <Row justify="between" align="center" wrap gap="xs">
        <Heading level={1}>Orca 远程控制中心</Heading>
        <Row gap="xs">
          <Button size="sm" icon="add" onPress={() => openNewTunnel()}>
            新建隧道
          </Button>
          <Button size="sm" variant="ghost" icon="refresh" onPress={() => void refresh(true)}>
            刷新
          </Button>
        </Row>
      </Row>
      <LegacyNpcCard />
      <OverviewCard />
      <MobileAccessCard />
      <VkeyCard />
      <NpcCard />
      <ExposeCard />
      <ShortcutsCard />
      <LegacyImportCard />
      {snap.tunnels.length === 0 ? (
        <EmptyState
          title="还没有隧道"
          description="点「新建隧道」，或「一键暴露本机 Orca」自动建一条指向 127.0.0.1:6768 的隧道。"
          icon="globe"
        />
      ) : (
        <Stack gap="sm">
          {snap.tunnels.map((row) => (
            <TunnelRowCard row={row} />
          ))}
        </Stack>
      )}
      <SettingsSummary />
    </Stack>
  )
}

export default function Panel() {
  const current = read(view)
  return (
    <Stack gap="md">
      {read(notice) ? (
        <Text size="xs" tone={read(noticeTone) === 'error' ? 'danger' : 'neutral'}>
          {read(notice)}
        </Text>
      ) : null}
      {current === 'main' ? <MainView /> : null}
      {current === 'tunnel' ? <TunnelForm /> : null}
      {current === 'pairing' ? <PairingView /> : null}
      {current === 'mobile' ? <MobileView /> : null}
    </Stack>
  )
}

export type { SettingsView }
