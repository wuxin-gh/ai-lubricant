// Shared runtime helpers for the Capy agent CLI (used by both the terminal mode in
// cli.ts and the ACP mode in acp.ts): config / cached credentials / device pairing /
// tunnel connection. Kept separate so importing acp.ts never runs cli.ts's main().
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import {
  deriveLogin,
  pairDevice,
  defaultDeviceName,
  CapyError,
} from '../capy/src/login.ts'
import { CapyDevice, type DeviceCallbacks } from '../capy/src/device.ts'

export const HOME = os.homedir()
export const CONFIG_DIR = path.join(HOME, '.capy-agent')
export const CONFIG_FILE = path.join(CONFIG_DIR, 'config.json')
export const CREDENTIALS_FILE = path.join(CONFIG_DIR, 'credentials.json')

export type Capability = 'off' | 'files' | 'full'

export interface Config {
  login: string
  model: string
  capability: Capability
  worktreeBase: string
  deviceName: string
}

export interface Credentials {
  clientJwt: string
  sessionId: string
  orgId: string
  capyApiKey: string
  accountId: string
  deviceId: string
  deviceToken: string
  deviceName: string
  proxy?: { mode: 'direct' | 'network'; url: string }
}

export function log(message: string): void {
  process.stderr.write(`[capy] ${message}\n`)
  // Also mirror to ~/.capy-agent/acp.log so all ACP diagnostics are in one file.
  try {
    fs.mkdirSync(CONFIG_DIR, { recursive: true, mode: 0o700 })
    fs.appendFileSync(path.join(CONFIG_DIR, 'acp.log'), `${new Date().toISOString()} [pid ${process.pid}] [capy] ${message}\n`, { mode: 0o600 })
  } catch {}
}

export function expandHome(raw: string): string {
  const value = (raw || '').trim()
  if (!value) return ''
  if (value === '~' || value.startsWith('~/')) return path.join(HOME, value.slice(1))
  return value
}

export function readJson<T>(file: string): T | null {
  try {
    return JSON.parse(fs.readFileSync(file, 'utf8')) as T
  } catch {
    return null
  }
}

export function writeJson(file: string, value: unknown): void {
  fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 })
  const tmp = `${file}.${process.pid}.tmp`
  fs.writeFileSync(tmp, `${JSON.stringify(value, null, 2)}\n`, { mode: 0o600 })
  fs.renameSync(tmp, file)
  try { fs.chmodSync(file, 0o600) } catch {}
}

export function loadConfig(): Config {
  const file = readJson<Partial<Config>>(CONFIG_FILE) ?? {}
  const env = process.env
  const capabilityRaw = String(env.CAPY_CAPABILITY ?? file.capability ?? 'files').trim().toLowerCase()
  const capability: Capability = capabilityRaw === 'off' || capabilityRaw === 'full' ? capabilityRaw : 'files'
  return {
    login: String(env.CAPY_LOGIN ?? file.login ?? '').trim(),
    model: String(env.CAPY_MODEL ?? file.model ?? '').trim(),
    capability,
    worktreeBase: expandHome(String(env.CAPY_WORKTREE_BASE ?? file.worktreeBase ?? '~/.capy/worktrees')),
    deviceName: String(env.CAPY_DEVICE_NAME ?? file.deviceName ?? '').trim() || defaultDeviceName(),
  }
}

export function loadCredentials(): Credentials | null {
  const value = readJson<Partial<Credentials>>(CREDENTIALS_FILE)
  if (!value) return null
  if (typeof value.deviceToken !== 'string' || !value.deviceToken.startsWith('capyd_')) return null
  if (!value.deviceId || !value.orgId || !value.clientJwt || !value.capyApiKey) return null
  return {
    clientJwt: value.clientJwt,
    sessionId: value.sessionId ?? '',
    orgId: value.orgId,
    capyApiKey: value.capyApiKey,
    accountId: value.accountId ?? '',
    deviceId: value.deviceId,
    deviceToken: value.deviceToken,
    deviceName: value.deviceName ?? '',
    ...(value.proxy ? { proxy: value.proxy } : {}),
  }
}

/** Derive login + pair a device from a login blob, then cache the credentials. */
export async function pairFromLogin(config: Config): Promise<Credentials> {
  if (!config.login) {
    throw new CapyError('credential_invalid',
      `还没有 Capy 登录信息：请设置 CAPY_LOGIN（Copy all as cURL 整段）或写入 ${CONFIG_FILE} 的 login 字段`)
  }
  log('正在换票并配对设备…')
  const derived = await deriveLogin(config.login)
  const paired = await pairDevice(config.login, config.deviceName)
  const credentials: Credentials = {
    clientJwt: derived.clientJwt,
    sessionId: derived.sessionId,
    orgId: derived.orgId,
    capyApiKey: derived.capyApiKey,
    accountId: derived.accountId,
    deviceId: paired.deviceId,
    deviceToken: paired.token,
    deviceName: paired.name,
  }
  writeJson(CREDENTIALS_FILE, credentials)
  log(`设备已配对：${credentials.deviceName}（${credentials.deviceId}）`)
  return credentials
}

/** Ensure we have paired credentials (pair from the login blob if nothing is cached). */
export async function ensureCredentials(config: Config): Promise<Credentials> {
  const cached = loadCredentials()
  if (cached) return cached
  return pairFromLogin(config)
}

export async function connectDevice(
  credentials: Credentials,
  config: Config,
  callbacks?: Partial<DeviceCallbacks>,
): Promise<CapyDevice> {
  const device = new CapyDevice({
    credential: {
      orgId: credentials.orgId,
      deviceId: credentials.deviceId,
      name: credentials.deviceName || config.deviceName,
      token: credentials.deviceToken,
    },
    worktreeBase: config.worktreeBase,
    capability: config.capability,
    callbacks: {
      onStatus: (state, detail) => {
        if (state !== 'connected') log(`隧道 ${state}${detail ? `：${detail}` : ''}`)
      },
      onActivity: (entry) => {
        const status = entry.ok ? 'ok' : 'failed'
        log(`执行 ${entry.handler}${entry.command ? ` · ${entry.command}` : ''} → ${status} (${entry.durationMs}ms)`)
      },
      onLog: (message) => log(message),
      ...callbacks,
    },
  })
  await device.ensure(20_000)
  return device
}

/** Connect, and re-pair once if the cached device token was rejected. */
export async function connectWithRetry(
  config: Config,
  credentials: Credentials,
  callbacks?: Partial<DeviceCallbacks>,
): Promise<{ device: CapyDevice; credentials: Credentials }> {
  try {
    const device = await connectDevice(credentials, config, callbacks)
    return { device, credentials }
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error)
    if (!/令牌被拒绝|token|401|403/iu.test(message) || !config.login) throw error
    log('缓存的设备令牌被拒，重新配对…')
    const fresh = await pairFromLogin(config)
    const device = await connectDevice(fresh, config, callbacks)
    return { device, credentials: fresh }
  }
}

/** Merge CLI flag overrides over the config file + env (flags win for this run). */
export function applyFlags(config: Config, flags: Record<string, string>): Config {
  const capabilityRaw = (flags.capability || config.capability).trim().toLowerCase()
  return {
    login: flags.login || config.login,
    model: flags.model || config.model,
    capability: capabilityRaw === 'off' || capabilityRaw === 'full' ? capabilityRaw : 'files',
    worktreeBase: flags['worktree-base'] ? expandHome(flags['worktree-base']) : config.worktreeBase,
    deviceName: flags['device-name'] || config.deviceName,
  }
}

// ---- Session persistence ----
// Orca may spawn a fresh ACP process per turn (and restarts on reconnect). Persist each
// session's conversation history + chosen model under ~/.capy-agent/sessions/ so
// `session/load` can resume the same session id without losing context.

export interface PersistedSession {
  id: string
  cwd: string
  model: string
  mode: string
  history: Array<{ role: string; content: string }>
  /** The Capy jam this session continues (turn 2+ appends to it). */
  threadId?: string | null
}

function sessionsDir(): string {
  return path.join(CONFIG_DIR, 'sessions')
}

function safeName(id: string): string {
  return id.replace(/[^A-Za-z0-9._-]+/gu, '_')
}

export function loadSessionRecord(id: string): PersistedSession | null {
  try {
    const file = path.join(sessionsDir(), `${safeName(id)}.json`)
    return readJson<PersistedSession>(file)
  } catch {
    return null
  }
}

export function saveSessionRecord(record: PersistedSession): void {
  try {
    const dir = sessionsDir()
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 })
    const file = path.join(dir, `${safeName(record.id)}.json`)
    const tmp = `${file}.${process.pid}.tmp`
    fs.writeFileSync(tmp, `${JSON.stringify(record)}\n`, { mode: 0o600 })
    fs.renameSync(tmp, file)
  } catch {
    // Best-effort.
  }
}
