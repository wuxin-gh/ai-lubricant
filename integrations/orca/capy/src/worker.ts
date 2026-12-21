// The plugin worker: holds the Capy device connections and answers the panel.
//
// Multiple devices: each paired device (one Capy account / one machine identity)
// gets its own tunnel, its own workspace subfolder, its own status and its own
// activity list. Devices are stored in the plugin's encrypted secrets
// (`capy.devices`); settings stay global (worktree base, capability, auto-connect).
//
// The worker is a long-lived Node process (status bar item keeps it running
// while the plugin is enabled), so the WebSocket tunnels stay connected and
// answer machine RPCs from the Capy cloud without the panel being open.
import type { OrcaWorkerApi } from 'orca/worker'
import type { DeviceCredential } from './types.ts'
import { CapyDevice, type DeviceCallbacks } from './device.ts'
import {
  pairDevice,
  defaultDeviceName,
  CapyError,
} from './login.ts'
import { writeCliCredentials, patchCliProxy } from './cli-credentials.ts'
import { readSessionBindings, clearPausedSessions, STALE_MS } from './sessions-reader.ts'
import { normalizeProxy, type ProxySetting } from './proxy.ts'
import { READY_TIMEOUT_MS } from './endpoints.ts'
import type { ActivityItem, DeviceStatus } from './protocol.ts'

/** How a tunnel is built; tests replace this to avoid a real WebSocket. */
export type DeviceFactory = (options: {
  credential: DeviceCredential
  worktreeBase: string
  capability: 'off' | 'files' | 'full'
  callbacks: DeviceCallbacks
  proxy?: ProxySetting
}) => CapyDevice

let deviceFactory: DeviceFactory = (options) => new CapyDevice(options)

/** Test seam: swap the CapyDevice constructor for a fake. Pass undefined to restore. */
export function setDeviceFactory(factory?: DeviceFactory): void {
  deviceFactory = factory ?? ((options) => new CapyDevice(options))
}

const DEVICES_KEY = 'capy.devices'
const LEGACY_CREDENTIAL_KEY = 'capy.device'
const ACTIVITY_KEY_PREFIX = 'capy.activity.'
const ACTIVITY_LIMIT = 50

interface SettingsShape {
  workspaceRoot: string
  deviceName: string
  capability: 'off' | 'files' | 'full'
  autoConnect: boolean
}

/** One paired device: its credential plus what the panel needs to label it. */
interface DeviceRecord extends DeviceCredential {
  /** Stable internal id (crypto.randomUUID). */
  readonly id: string
  /** Display label shown in the panel; defaults to the device name. */
  label: string
  /** Per-account proxy (direct | network + url). */
  proxy?: ProxySetting
}

interface DeviceRuntime {
  record: DeviceRecord
  device: CapyDevice | null
  lastError: string
  attempts: number
  connectedAt: number | null
  connecting: Promise<boolean> | null
}

function expandHome(raw: string): string {
  const value = (raw || '').trim()
  if (!value) return ''
  if (value === '~' || value.startsWith('~/')) return `${process.env.HOME || ''}${value.slice(1)}`
  return value
}

function resolveWorktreeBase(raw: string): string {
  const expanded = expandHome(raw)
  if (expanded) return expanded
  return `${process.env.HOME || ''}/.capy/worktrees`
}

function deviceNameOf(settings: SettingsShape): string {
  const name = (settings.deviceName || '').trim()
  if (name) return name.slice(0, 80)
  return defaultDeviceName()
}

/** Workspace root for one device: `<base>/<device label>` so devices never share files. */
function workspaceBaseFor(settings: SettingsShape, record: DeviceRecord): string {
  const base = resolveWorktreeBase(settings.workspaceRoot)
  // Keep letters/digits from any script (Chinese labels stay readable), drop path
  // separators and control characters so the leaf is one safe directory name.
  const leaf = (record.label || record.name || record.id)
    .replace(/[^\p{L}\p{N}._@-]+/gu, '-')
    .replace(/^-+|-+$/gu, '')
    || record.id
  return `${base}/${leaf}`
}

function newId(): string {
  return globalThis.crypto?.randomUUID?.() ?? `capy-${Date.now()}-${Math.floor(Math.random() * 1e6)}`
}

class CapyDeviceHost {
  private readonly orca: OrcaWorkerApi
  private settings: SettingsShape = {
    workspaceRoot: '~/.capy/worktrees',
    deviceName: '',
    capability: 'files',
    autoConnect: true,
  }
  private runtimes = new Map<string, DeviceRuntime>()
  private ready: Promise<void> = Promise.resolve()
  private startedAt = Date.now()
  /** Interval handle for the periodic session/binding cleanup. */
  private maintenanceTimer: ReturnType<typeof setInterval> | null = null

  constructor(orca: OrcaWorkerApi) {
    this.orca = orca
  }

  activate(): void {
    // Register handlers synchronously so the first panel request can never race
    // the settings/secret load; the load itself is a short background task.
    this.orca.panels.handle('capy.devices', async () => {
      await this.whenReady()
      return { devices: this.statuses() }
    })
    this.orca.panels.handle('capy.pair', async (input) => {
      await this.whenReady()
      return this.pair(input)
    })
    this.orca.panels.handle('capy.unpair', async ({ id }) => {
      await this.whenReady()
      return this.unpair(id)
    })
    this.orca.panels.handle('capy.connect', async (input) => {
      await this.whenReady()
      return this.connect(input?.id)
    })
    this.orca.panels.handle('capy.activity', async (input) => {
      await this.whenReady()
      return { items: await this.activity(input?.id) }
    })
    this.orca.panels.handle('capy.sessions', async () => {
      await this.whenReady()
      return { sessions: readSessionBindings() }
    })
    this.orca.panels.handle('capy.clearSessions', async (input) => {
      await this.whenReady()
      const result = clearPausedSessions(input?.all === true)
      this.publishStatus()
      return result
    })
    this.orca.panels.handle('capy.update', async (input) => {
      await this.whenReady()
      return this.update(input)
    })
    this.ready = this.bootstrap()
    this.startMaintenance()
  }

  /** Periodic housekeeping so paused sessions & stale bindings never pile up. */
  private startMaintenance(): void {
    const run = (): void => {
      try {
        const { removedSessions, removedBindings } = clearPausedSessions(false)
        if (removedSessions || removedBindings) {
          this.orca.log(`[capy] 清理过期会话 ${removedSessions} 个、过期绑定 ${removedBindings} 个`)
        }
      } catch { /* best-effort */ }
      void this.orca.panels.post('capy.status', { devices: this.statuses() }).catch(() => {})
    }
    // First pass shortly after load, then hourly.
    const first = setTimeout(run, 10_000)
    first.unref?.()
    this.maintenanceTimer = setInterval(run, 60 * 60_000)
    this.maintenanceTimer.unref?.()
    void STALE_MS
  }

  async deactivate(): Promise<void> {
    if (this.maintenanceTimer) {
      clearInterval(this.maintenanceTimer)
      this.maintenanceTimer = null
    }
    for (const runtime of this.runtimes.values()) {
      runtime.device?.close()
      runtime.device = null
    }
  }

  private async whenReady(): Promise<void> {
    await this.ready
  }

  private async bootstrap(): Promise<void> {
    await this.reloadSettings()
    await this.loadDevices()
    if (this.settings.autoConnect) {
      for (const runtime of this.runtimes.values()) void this.connectOne(runtime)
    } else {
      this.publishStatus()
    }
  }

  private async reloadSettings(): Promise<void> {
    const settings = await this.orca.settings.get()
    const raw = settings as Record<string, unknown>
    this.settings = {
      workspaceRoot: String(raw.workspaceRoot ?? '~/.capy/worktrees'),
      deviceName: String(raw.deviceName ?? ''),
      capability: (['off', 'files', 'full'].includes(String(raw.capability)) ? String(raw.capability) : 'files') as SettingsShape['capability'],
      autoConnect: raw.autoConnect !== false,
    }
    this.orca.settings.onDidChange(() => {
      void this.reloadSettings().then(() => {
        // Capability / workspace changes need fresh connections to take effect.
        for (const runtime of this.runtimes.values()) {
          if (runtime.device) {
            runtime.device.close()
            runtime.device = null
          }
          if (this.settings.autoConnect) void this.connectOne(runtime)
        }
        this.publishStatus()
      })
    })
  }

  private async loadDevices(): Promise<void> {
    this.runtimes.clear()
    const raw = await this.orca.secrets.get(DEVICES_KEY)
    let records: DeviceRecord[] = []
    if (raw) {
      try {
        const parsed: unknown = JSON.parse(raw)
        if (Array.isArray(parsed)) {
          records = parsed.filter((item): item is DeviceRecord => {
            if (!item || typeof item !== 'object') return false
            const record = item as Partial<DeviceRecord>
            return typeof record.id === 'string' && record.id.length > 0
              && typeof record.token === 'string' && record.token.startsWith('capyd_')
              && typeof record.deviceId === 'string' && record.deviceId.length > 0
              && typeof record.orgId === 'string' && record.orgId.length > 0
          })
        }
      } catch {
        records = []
      }
    }
    // Migrate a single-device credential left by 0.1.0 into the device list.
    if (records.length === 0) {
      const legacy = await this.orca.secrets.get(LEGACY_CREDENTIAL_KEY)
      if (legacy) {
        try {
          const parsed = JSON.parse(legacy) as Partial<DeviceCredential>
          if (parsed && typeof parsed.token === 'string' && parsed.token.startsWith('capyd_') && parsed.deviceId && parsed.orgId) {
            records = [{
              id: newId(),
              label: parsed.name || deviceNameOf(this.settings),
              orgId: parsed.orgId,
              deviceId: parsed.deviceId,
              name: parsed.name || deviceNameOf(this.settings),
              token: parsed.token,
            }]
          }
        } catch {
          // Ignore an unreadable legacy value; it is overwritten on next pair.
        }
      }
    }
    for (const record of records) {
      this.runtimes.set(record.id, {
        record,
        device: null,
        lastError: '',
        attempts: 0,
        connectedAt: null,
        connecting: null,
      })
    }
    if (records.length > 0) {
      // Persist the migrated list and drop the legacy single-device key.
      await this.saveDevices()
      await this.orca.secrets.delete(LEGACY_CREDENTIAL_KEY).catch(() => {})
    }
  }

  private async saveDevices(): Promise<void> {
    const records = [...this.runtimes.values()].map((runtime) => runtime.record)
    await this.orca.secrets.set(DEVICES_KEY, JSON.stringify(records))
  }

  private statusOf(runtime: DeviceRuntime): DeviceStatus {
    const record = runtime.record
    return {
      id: record.id,
      label: record.label,
      deviceName: record.name || deviceNameOf(this.settings),
      deviceId: record.deviceId,
      orgId: record.orgId,
      capability: this.settings.capability,
      workspaceBase: workspaceBaseFor(this.settings, record),
      connected: Boolean(runtime.device && runtime.device.info.connected),
      connectedAt: runtime.connectedAt,
      attempts: runtime.attempts,
      lastError: runtime.lastError,
      ...(record.proxy ? { proxy: record.proxy } : {}),
    }
  }

  private statuses(): DeviceStatus[] {
    return [...this.runtimes.values()].map((runtime) => this.statusOf(runtime))
  }

  private publishStatus(): void {
    const devices = this.statuses()
    this.orca.panels.post('capy.status', { devices })
    const connected = devices.filter((device) => device.connected).length
    const errored = devices.some((device) => !device.connected && device.lastError)
    this.orca.host.call('statusBar.update', {
      id: 'capy-status',
      text: devices.length === 0
        ? 'Capy device: none'
        : `Capy device: ${connected}/${devices.length}`,
      tone: connected > 0 ? 'success' : errored ? 'warning' : 'neutral',
      tooltip: devices.length === 0
        ? 'No Capy device paired yet; open the Capy Device panel to pair one'
        : devices.map((device) => `${device.label}: ${device.connected ? 'connected' : device.lastError ? 'error' : 'offline'}`).join('\n'),
    }).catch(() => {})
  }

  private async pair(input: {
    kind?: 'login' | 'import'
    token?: string
    deviceId?: string
    orgId?: string
    deviceName?: string
    label?: string
  }): Promise<{ device: DeviceStatus }> {
    const deviceName = input.deviceName?.trim() || deviceNameOf(this.settings)
    const label = input.label?.trim() || deviceName
    let credential: DeviceCredential

    if (input.kind === 'import' || (input.token && input.deviceId && input.orgId)) {
      // Import mode: the token came from the Capy device page or the channel spec.
      const deviceId = (input.deviceId ?? '').trim()
      const orgId = (input.orgId ?? '').trim()
      const token = (input.token ?? '').trim()
      if (!deviceId || !orgId || !token) {
        throw new CapyError('invalid_request', '设备令牌导入需要 deviceId、orgId 与 capyd_ 令牌三项')
      }
      if (!token.startsWith('capyd_')) {
        throw new CapyError('invalid_request', '设备令牌必须以 capyd_ 开头')
      }
      credential = { orgId, deviceId, name: deviceName, token }
    } else {
      // Full pairing: paste the login blob; derive JWT, org, device code.
      const loginBlob = String(input.token ?? '')
      if (!loginBlob.trim()) {
        throw new CapyError('invalid_request', '请粘贴 Capy 登录串（Copy all as cURL 整段，或带 __client 的 Cookie 头）')
      }
      const result = await pairDevice(loginBlob, deviceName)
      credential = { orgId: result.orgId, deviceId: result.deviceId, name: result.name, token: result.token }
      // Bridge to the CLI/ACP credential file so Orca's Devin chat (capy-agent) has a
      // login and can read Capy's model catalog. Proxy is added later via update().
      writeCliCredentials({
        clientJwt: result.clientJwt,
        sessionId: result.sessionId,
        orgId: result.orgId,
        capyApiKey: result.capyApiKey,
        accountId: result.accountId,
        deviceId: result.deviceId,
        deviceToken: result.token,
        deviceName: result.name,
      })
    }

    // Pairing the same device again updates the existing entry instead of duplicating it.
    const existing = [...this.runtimes.values()].find((runtime) => runtime.record.deviceId === credential.deviceId && runtime.record.orgId === credential.orgId)
    const record: DeviceRecord = {
      id: existing?.record.id ?? newId(),
      label,
      orgId: credential.orgId,
      deviceId: credential.deviceId,
      name: credential.name,
      token: credential.token,
    }
    if (existing) {
      existing.device?.close()
      existing.device = null
      existing.record = record
      existing.lastError = ''
    } else {
      this.runtimes.set(record.id, {
        record,
        device: null,
        lastError: '',
        attempts: 0,
        connectedAt: null,
        connecting: null,
      })
    }
    await this.saveDevices()
    const runtime = this.runtimes.get(record.id)!
    await this.connectOne(runtime)
    this.publishStatus()
    return { device: this.statusOf(runtime) }
  }

  private async unpair(id: string): Promise<{ ok: true }> {
    const runtime = this.runtimes.get(id)
    if (runtime) {
      runtime.device?.close()
      runtime.device = null
      this.runtimes.delete(id)
      await this.saveDevices()
    }
    this.publishStatus()
    return { ok: true }
  }

  private async update(input: {
    id: string
    label?: string
    deviceName?: string
    proxy?: ProxySetting
  }): Promise<{ device: DeviceStatus }> {
    const runtime = this.runtimes.get(input.id)
    if (!runtime) throw new CapyError('invalid_request', '没有这个设备')
    const next: DeviceRecord = { ...runtime.record }
    if (typeof input.label === 'string' && input.label.trim()) next.label = input.label.trim()
    if (typeof input.deviceName === 'string') next.name = input.deviceName.trim() || next.name
    if (input.proxy !== undefined) next.proxy = normalizeProxy(input.proxy)
    const connectionChanged = JSON.stringify(runtime.record.proxy ?? null) !== JSON.stringify(next.proxy ?? null)
    runtime.record = next
    await this.saveDevices()
    // Keep the ACP chat client's proxy in sync (it only patches the proxy field).
    if (connectionChanged) patchCliProxy(next.proxy ?? { mode: 'direct', url: '' })
    // A proxy change requires a fresh tunnel to take effect.
    if (connectionChanged) {
      runtime.device?.close()
      runtime.device = null
      if (this.settings.autoConnect) void this.connectOne(runtime)
    }
    this.publishStatus()
    return { device: this.statusOf(runtime) }
  }

  private async connect(id?: string): Promise<{ connected: boolean; error: string }> {
    if (id) {
      const runtime = this.runtimes.get(id)
      if (!runtime) return { connected: false, error: '没有这个设备' }
      const connected = await this.connectOne(runtime)
      return { connected, error: connected ? '' : runtime.lastError }
    }
    const results = await Promise.all([...this.runtimes.values()].map((runtime) => this.connectOne(runtime)))
    const connected = results.some(Boolean)
    const error = results.every(Boolean) ? '' : [...this.runtimes.values()].map((runtime) => runtime.lastError).filter(Boolean)[0] ?? ''
    return { connected, error }
  }

  private connectOne(runtime: DeviceRuntime): Promise<boolean> {
    if (runtime.connecting) return runtime.connecting
    runtime.connecting = this.connectLocked(runtime).finally(() => {
      runtime.connecting = null
    })
    return runtime.connecting
  }

  private async connectLocked(runtime: DeviceRuntime): Promise<boolean> {
    const record = runtime.record
    runtime.attempts += 1
    runtime.lastError = ''
    runtime.device?.close()
    runtime.device = deviceFactory({
      credential: { ...record, name: record.name || deviceNameOf(this.settings) },
      worktreeBase: workspaceBaseFor(this.settings, record),
      capability: this.settings.capability,
      ...(record.proxy ? { proxy: record.proxy } : {}),
      callbacks: {
        onStatus: (state, detail) => {
          if (state === 'connected') {
            runtime.connectedAt = Date.now()
            runtime.lastError = ''
          } else if (state === 'rejected') {
            runtime.lastError = detail ?? '设备令牌被 Capy 拒绝，请重新配对设备'
            runtime.device = null
          } else if (state === 'offline') {
            runtime.lastError = detail ?? ''
          }
          this.publishStatus()
        },
        onActivity: (entry) => {
          void this.recordActivity(record.id, entry)
        },
        onLog: (message) => this.orca.log(`[capy:${record.label}] ${message}`),
      },
    })
    try {
      await runtime.device.ensure(READY_TIMEOUT_MS)
      runtime.lastError = ''
      this.publishStatus()
      return true
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error)
      runtime.lastError = message
      this.publishStatus()
      return false
    }
  }

  private async recordActivity(
    deviceId: string,
    entry: { handler: string; command: string; ok: boolean; durationMs: number; detail?: string },
  ): Promise<void> {
    const item: ActivityItem = {
      handler: entry.handler,
      command: entry.command,
      ok: entry.ok,
      durationMs: entry.durationMs,
      at: Date.now(),
      ...(entry.detail ? { detail: entry.detail } : {}),
    }
    const key = `${ACTIVITY_KEY_PREFIX}${deviceId}`
    try {
      const raw = await this.orca.storage.get(key)
      const items = Array.isArray(raw) ? raw.slice(0, ACTIVITY_LIMIT) : []
      items.unshift(item)
      await this.orca.storage.set(key, items.slice(0, ACTIVITY_LIMIT))
    } catch {
      // Activity is best-effort; never break an RPC over it.
    }
    this.orca.panels.post('capy.activity', { deviceId, item })
  }

  private async activity(deviceId?: string): Promise<ActivityItem[]> {
    if (deviceId) {
      const raw = await this.orca.storage.get(`${ACTIVITY_KEY_PREFIX}${deviceId}`)
      return Array.isArray(raw) ? raw as ActivityItem[] : []
    }
    // All devices merged, newest first.
    const merged: ActivityItem[] = []
    for (const runtime of this.runtimes.values()) {
      const raw = await this.orca.storage.get(`${ACTIVITY_KEY_PREFIX}${runtime.record.id}`)
      if (Array.isArray(raw)) merged.push(...(raw as ActivityItem[]))
    }
    return merged.sort((a, b) => b.at - a.at).slice(0, ACTIVITY_LIMIT)
  }
}

let host: CapyDeviceHost | null = null

export default function activate(orca: OrcaWorkerApi): void {
  host = new CapyDeviceHost(orca)
  host.activate()
}

export async function deactivate(): Promise<void> {
  await host?.deactivate()
  host = null
}
