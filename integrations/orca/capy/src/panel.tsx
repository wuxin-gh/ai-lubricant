// No build step: Orca strips the types and compiles the JSX when the panel loads.
//
// The panel is a LIST OF ACCOUNT CARDS — one Card per paired Capy account/device, each
// with inline editing (label, device name, per-account proxy) and connect/remove
// actions, followed by a trailing "add account" Card for pairing a new one.
import {
  atom,
  Badge,
  Box,
  Button,
  Callout,
  Card,
  EmptyState,
  Field,
  Heading,
  Input,
  List,
  ListItem,
  plugin,
  read,
  Row,
  Select,
  set,
  Spinner,
  Stack,
  Switch,
  Text,
  Textarea,
  update,
  Collapsible,
  type PanelContext
} from 'orca'
import type { ActivityItem, DeviceStatus, SessionBinding } from './protocol.ts'

type ProxySetting = { mode: 'direct' | 'network'; url: string }

const devices = atom<DeviceStatus[]>([])
const sessions = atom<SessionBinding[]>([])
// Which account card is expanded for editing / activity (null = none).
const openId = atom<string | null>(null)
const activity = atom<ActivityItem[]>([])
const busy = atom<'idle' | 'pairing' | 'connecting' | 'unpairing' | 'saving'>('idle')
const error = atom<string | null>(null)

// Add-account form state.
const addOpen = atom(false)
const addKind = atom<'login' | 'import'>('login')
const loginBlob = atom('')
const newLabel = atom('')
const importDeviceId = atom('importDeviceId', '', { persist: 'plugin' })
const importOrgId = atom('importOrgId', '', { persist: 'plugin' })
const importToken = atom('')
const importName = atom('importName', '', { persist: 'plugin' })

// Draft edits per account id (so typing does not clobber the live status).
const drafts = atom<Record<string, { label: string; deviceName: string; proxyMode: 'direct' | 'network'; proxyUrl: string }>>({})

function messageOf(exc: unknown): string {
  if (exc && typeof exc === 'object' && 'message' in exc) return String((exc as { message: unknown }).message)
  return String(exc)
}

function proxyOf(device: DeviceStatus): ProxySetting {
  const p = device.proxy
  if (p && p.mode === 'network' && p.url) return p
  return { mode: 'direct', url: '' }
}

function ensureDraft(device: DeviceStatus): { label: string; deviceName: string; proxyMode: 'direct' | 'network'; proxyUrl: string } {
  const existing = read(drafts)[device.id]
  if (existing) return existing
  const proxy = proxyOf(device)
  return { label: device.label, deviceName: device.deviceName, proxyMode: proxy.mode, proxyUrl: proxy.url }
}

function patchDraft(id: string, patch: Partial<{ label: string; deviceName: string; proxyMode: 'direct' | 'network'; proxyUrl: string }>): void {
  update(drafts, (all) => ({ ...all, [id]: { ...all[id], ...patch } }))
}

async function refresh(): Promise<void> {
  try {
    const answer = await plugin.request('capy.devices')
    set(devices, answer.devices)
  } catch (exc) {
    set(error, messageOf(exc))
  }
  await refreshSessions()
}

async function refreshSessions(): Promise<void> {
  try {
    const answer = await plugin.request('capy.sessions')
    set(sessions, answer.sessions)
  } catch (exc) {
    set(error, messageOf(exc))
  }
}

async function refreshActivity(id: string): Promise<void> {
  try {
    const answer = await plugin.request('capy.activity', { id })
    set(activity, answer.items)
  } catch (exc) {
    set(error, messageOf(exc))
  }
}

async function toggleOpen(device: DeviceStatus): Promise<void> {
  set(error, null)
  if (read(openId) === device.id) {
    set(openId, null)
    return
  }
  if (!read(drafts)[device.id]) {
    const proxy = proxyOf(device)
    patchDraft(device.id, { label: device.label, deviceName: device.deviceName, proxyMode: proxy.mode, proxyUrl: proxy.url })
  }
  set(openId, device.id)
  await refreshActivity(device.id)
}

async function save(device: DeviceStatus): Promise<void> {
  const draft = read(drafts)[device.id] ?? ensureDraft(device)
  set(busy, 'saving')
  set(error, null)
  try {
    await plugin.request('capy.update', {
      id: device.id,
      label: draft.label.trim() || device.label,
      deviceName: draft.deviceName.trim(),
      proxy: { mode: draft.proxyMode, url: draft.proxyMode === 'network' ? draft.proxyUrl.trim() : '' },
    })
    await refresh()
  } catch (exc) {
    set(error, messageOf(exc))
  } finally {
    set(busy, 'idle')
  }
}

async function connect(id: string): Promise<void> {
  set(busy, 'connecting')
  set(error, null)
  try {
    const answer = await plugin.request('capy.connect', { id })
    if (!answer.connected && answer.error) set(error, answer.error)
    await refresh()
  } catch (exc) {
    set(error, messageOf(exc))
  } finally {
    set(busy, 'idle')
  }
}

async function unpair(id: string): Promise<void> {
  set(busy, 'unpairing')
  set(error, null)
  try {
    await plugin.request('capy.unpair', { id })
    if (read(openId) === id) set(openId, null)
    await refresh()
  } catch (exc) {
    set(error, messageOf(exc))
  } finally {
    set(busy, 'idle')
  }
}

async function pairWithLogin(): Promise<void> {
  const blob = read(loginBlob).trim()
  if (!blob) {
    set(error, '请先粘贴 Capy 登录串')
    return
  }
  set(busy, 'pairing')
  set(error, null)
  try {
    const answer = await plugin.request('capy.pair', {
      kind: 'login',
      token: blob,
      ...(read(importName).trim() ? { deviceName: read(importName).trim() } : {}),
      ...(read(newLabel).trim() ? { label: read(newLabel).trim() } : {}),
    })
    set(loginBlob, '')
    set(newLabel, '')
    set(addOpen, false)
    set(openId, answer.device.id)
    await refresh()
  } catch (exc) {
    set(error, messageOf(exc))
  } finally {
    set(busy, 'idle')
  }
}

async function pairWithToken(): Promise<void> {
  const deviceId = read(importDeviceId).trim()
  const orgId = read(importOrgId).trim()
  const token = read(importToken).trim()
  if (!deviceId || !orgId || !token) {
    set(error, '设备令牌导入需要 deviceId、orgId 与 capyd_ 令牌三项')
    return
  }
  set(busy, 'pairing')
  set(error, null)
  try {
    const answer = await plugin.request('capy.pair', {
      kind: 'import',
      deviceId,
      orgId,
      token,
      ...(read(importName).trim() ? { deviceName: read(importName).trim() } : {}),
      ...(read(newLabel).trim() ? { label: read(newLabel).trim() } : {}),
    })
    set(importToken, '')
    set(newLabel, '')
    set(addOpen, false)
    set(openId, answer.device.id)
    await refresh()
  } catch (exc) {
    set(error, messageOf(exc))
  } finally {
    set(busy, 'idle')
  }
}

/** Runs once before the first render; what it pushes to `subscriptions` ends with the panel. */
export function setup(ctx: PanelContext): void {
  ctx.subscriptions.push(plugin.on('capy.status', ({ devices: next }) => set(devices, next)))
  ctx.subscriptions.push(plugin.on('capy.activity', ({ deviceId, item }) => {
    if (deviceId === read(openId)) update(activity, (list) => [item, ...list].slice(0, 50))
  }))
  void refresh()
}

function toneOf(device: DeviceStatus): 'success' | 'warning' | 'neutral' {
  if (device.connected) return 'success'
  return device.lastError ? 'warning' : 'neutral'
}

function stateOf(device: DeviceStatus): string {
  if (device.connected) return '已连接'
  return device.lastError ? '错误' : '离线'
}

function AccountCard({ device }: { device: DeviceStatus }) {
  const open = read(openId) === device.id
  const draft = ensureDraft(device)
  const state = read(busy)
  return (
    <Card>
      <Stack gap="sm">
        <Row justify="between" align="center">
          <Row gap="sm" align="center">
            <Text weight="semibold">{device.label}</Text>
            <Badge tone={toneOf(device)}>{stateOf(device)}</Badge>
          </Row>
          <Row gap="xs" align="center">
            <Button variant="ghost" size="sm" onPress={() => void toggleOpen(device)}>
              {open ? '收起' : '编辑'}
            </Button>
          </Row>
        </Row>

        <Text muted size="xs">
          {device.deviceName} · {device.capability} · {device.proxy && device.proxy.mode === 'network' ? `代理 ${device.proxy.url || '（未填）'}` : '直连'}
        </Text>
        {device.lastError ? <Callout tone="warning" title="隧道异常">{device.lastError}</Callout> : null}

        <Row gap="sm">
          <Button variant="solid" tone="accent" disabled={state !== 'idle'} onPress={() => void connect(device.id)}>
            {state === 'connecting' ? '连接中…' : '连接'}
          </Button>
          <Button variant="outline" disabled={state !== 'idle'} onPress={() => void unpair(device.id)}>
            {state === 'unpairing' ? '断开中…' : '断开并删除'}
          </Button>
        </Row>

        {open ? (
          <Stack gap="sm">
            <Input
              label="显示标签"
              value={draft.label}
              onChange={(value) => patchDraft(device.id, { label: value })}
            />
            <Input
              label="设备名（Capy 端显示）"
              value={draft.deviceName}
              onChange={(value) => patchDraft(device.id, { deviceName: value })}
            />
            <Select
              label="网络出口"
              value={draft.proxyMode}
              options={[
                { value: 'direct', label: '直连（不使用代理）' },
                { value: 'network', label: '代理（network）' },
              ]}
              onChange={(value) => patchDraft(device.id, { proxyMode: value === 'network' ? 'network' : 'direct' })}
            />
            {draft.proxyMode === 'network' ? (
              <Field label="代理地址" description="如 http://127.0.0.1:7890 或 socks5://host:1080（隧道 WSS 与聊天 SSE 都走它）">
                <Input
                  label="代理地址"
                  labelHidden
                  placeholder="http://127.0.0.1:7890"
                  value={draft.proxyUrl}
                  onChange={(value) => patchDraft(device.id, { proxyUrl: value })}
                />
              </Field>
            ) : null}
            <Row gap="sm">
              <Button variant="solid" disabled={state !== 'idle'} onPress={() => void save(device)}>
                {state === 'saving' ? '保存中…' : '保存'}
              </Button>
            </Row>

            <Text muted size="xs">deviceId：{device.deviceId}</Text>
            <Text muted size="xs">orgId：{device.orgId}</Text>
            <Text muted size="xs">工作区：{device.workspaceBase}</Text>

            <Box scroll="y" maxHeight={200} border radius="sm" padding="xs">
              {read(activity).length === 0 ? (
                <Text muted size="xs">还没有收到云端指令</Text>
              ) : (
                <List label="最近指令">
                  {read(activity).map((item, index) => (
                    <ListItem
                      key={`${item.at}-${index}`}
                      title={`${item.handler}${item.command ? ` · ${item.command}` : ''}`}
                      description={`${item.ok ? '成功' : '失败'} · ${item.durationMs}ms${item.detail ? ` · ${item.detail}` : ''}`}
                      icon={item.ok ? 'check' : 'warning'}
                    />
                  ))}
                </List>
              )}
            </Box>
          </Stack>
        ) : null}
      </Stack>
    </Card>
  )
}

function AddCard() {
  const state = read(busy)
  const open = read(addOpen)
  return (
    <Card>
      <Stack gap="sm">
        <Row justify="between" align="center">
          <Text weight="semibold">添加账号</Text>
          <Button variant="ghost" size="sm" onPress={() => set(addOpen, !open)}>
            {open ? '收起' : '展开'}
          </Button>
        </Row>
        {open ? (
          <Stack gap="sm">
            <Select
              label="配对方式"
              value={read(addKind)}
              options={[
                { value: 'login', label: '粘贴 Capy 登录串（Copy all as cURL）' },
                { value: 'import', label: '导入已有设备令牌（deviceId / orgId / capyd_）' },
              ]}
              onChange={(value) => set(addKind, value === 'import' ? 'import' : 'login')}
            />
            <Input
              label="显示标签（可选）"
              placeholder="例如：工作机 / 小号 A"
              value={read(newLabel)}
              onChange={(value) => set(newLabel, value)}
            />
            {read(addKind) === 'login' ? (
              <Stack gap="sm">
                <Text muted size="xs">
                  在 capy.ai 已登录页面按 F12 → Network → 右键任意请求 → Copy → Copy all as cURL，整段粘贴。
                </Text>
                <Textarea
                  label="Capy 登录串"
                  labelHidden
                  rows={4}
                  placeholder={"curl 'https://api.capy.ai/app/me' -H 'cookie: __client=...; __session=...' ..."}
                  value={read(loginBlob)}
                  onChange={(value) => set(loginBlob, value)}
                />
                <Row gap="sm">
                  <Button variant="solid" disabled={state !== 'idle'} onPress={pairWithLogin}>
                    配对并连接
                  </Button>
                </Row>
              </Stack>
            ) : (
              <Stack gap="sm">
                <Input label="deviceId" placeholder="device_…" value={read(importDeviceId)} onChange={(value) => set(importDeviceId, value)} />
                <Input label="orgId" placeholder="org_…" value={read(importOrgId)} onChange={(value) => set(importOrgId, value)} />
                <Input label="设备名（可选）" placeholder="留空用主机名" value={read(importName)} onChange={(value) => set(importName, value)} />
                <Input label="capyd_ 令牌" type="password" placeholder="capyd_…" value={read(importToken)} onChange={(value) => set(importToken, value)} />
                <Row gap="sm">
                  <Button variant="outline" disabled={state !== 'idle'} onPress={pairWithToken}>
                    导入并连接
                  </Button>
                </Row>
              </Stack>
            )}
          </Stack>
        ) : null}
      </Stack>
    </Card>
  )
}

export default function Panel() {
  const list = read(devices)
  const state = read(busy)
  const failure = read(error)

  return (
    <Stack gap="md">
      <Row justify="between" align="center">
        <Heading>Capy 账号</Heading>
        <Row gap="sm" align="center">
          <Badge tone={list.some((device) => device.connected) ? 'success' : 'neutral'}>
            {list.filter((device) => device.connected).length}/{list.length}
          </Badge>
          <Button variant="ghost" size="sm" onPress={() => void refresh()}>刷新</Button>
        </Row>
      </Row>

      <Text muted size="xs">
        每个账号一条独立隧道：Capy 云端通过它执行命令、读写工作区文件。可分别设置每个账号的网络代理。
      </Text>

      {failure ? <Callout tone="danger" title="操作失败">{failure}</Callout> : null}

      {state === 'pairing' ? (
        <Row gap="sm" align="center">
          <Spinner label="正在与 Capy 配对" />
          <Text muted size="xs">正在读账号、申请并批准设备码…</Text>
        </Row>
      ) : null}

      {list.length === 0 ? (
        <EmptyState title="还没有账号" description="在下面「添加账号」里粘贴 Capy 登录串，或导入已有设备令牌。" icon="plug" />
      ) : null}

      <Stack gap="sm">
        {list.map((device) => (
          <AccountCard key={device.id} device={device} />
        ))}
        <AddCard />
      </Stack>

      <SessionsSection />

      <Text muted size="xs">
        远程能力档在 Orca 设置里改（off / files / full）。full 允许云端 bash，以你的用户权限执行，注意风险。
      </Text>
    </Stack>
  )
}

/** Orca sessionId <-> Capy jam <-> workspace bindings, so mismatches are visible. */
async function clearPaused(all: boolean): Promise<void> {
  set(busy, 'unpairing')
  set(error, null)
  try {
    const res = await plugin.request('capy.clearSessions', { all })
    await refreshSessions()
    void res
  } catch (exc) {
    set(error, messageOf(exc))
  } finally {
    set(busy, 'idle')
  }
}

function SessionsSection() {
  const all = read(sessions)
  const state = read(busy)
  return (
    <Collapsible title={`会话绑定（${all.length}）`}>
      <Stack gap="sm">
        <Row gap="sm">
          <Button variant="outline" size="sm" disabled={state !== 'idle'} onPress={() => void clearPaused(false)}>
            清空暂停的会话
          </Button>
          <Button variant="ghost" size="sm" disabled={state !== 'idle'} onPress={() => void clearPaused(true)}>
            清空全部
          </Button>
          <Button variant="ghost" size="sm" onPress={() => void refreshSessions()}>刷新</Button>
        </Row>
        <Text muted size="xs">
          定时任务每小时清理超过 2 小时未活动的会话与工作区绑定；也可手动清空。清空后下一次对话会新建 Capy 会话。
        </Text>
        {all.length === 0 ? (
          <EmptyState title="还没有会话绑定" description="在 Orca 里发起过一次 Devin 对话后，这里会显示 Orca 会话、Capy 会话与工作区的对应关系。" icon="link" />
        ) : (
          <Box scroll="y" maxHeight={320} border radius="sm" padding="xs">
            <List label="Orca 会话 → Capy 会话">
              {all.map((s) => (
                <ListItem
                  key={s.sessionId}
                  title={`${s.threadId ? 'jam' : '未建会话'} · ${s.cwd || '—'}`}
                  description={`session ${s.sessionId}${s.threadId ? ` · ${s.threadId}` : ''} · ${s.model || '—'} · ${s.historyLength} 条消息 · ${new Date(s.updatedAt).toLocaleString()}`}
                  icon={s.threadId ? 'check' : 'plug'}
                />
              ))}
            </List>
          </Box>
        )}
      </Stack>
    </Collapsible>
  )
}
