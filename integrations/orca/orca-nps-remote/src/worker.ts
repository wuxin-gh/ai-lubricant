// Orca 插件 worker 入口：把 `orca` 宿主 API 接到 NpsService 的注入点上。
//
// 存储分工：
//   * vkey → orca.secrets（加密文件；不进普通 storage、不进日志、不进 argv）；
//   * 隧道配置 → orca.storage（插件私有目录，普通 JSON，绝不含 vkey）；
//   * 设置（域名 / bridge 端口 / npc 路径 / Orca 端口）→ orca.settings（manifest 声明）。
//
// 进程生命周期：
//   * 只 spawn 本插件自己的 npc；`deactivate` 时优雅关闭；
//   * npc 配置文件写进私有临时目录（0700 目录 + 0600 文件），停止时删除；
//   * worker 重启后不自动连公网（未经主人确认不主动连 NPS）；只清理上个 worker 遗留的
//     本插件 npc 孤儿进程（据记录的 confDir 校验命令行，避免误杀无关进程）。
import { spawn } from 'node:child_process'
import { execFile } from 'node:child_process'
import { chmod, mkdtemp, readFile, rm, writeFile, access } from 'node:fs/promises'
import { constants as fsConstants } from 'node:fs'
import { connect } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import type { JsonValue, OrcaWorkerApi } from 'orca/worker'
import { NpsService, DEFAULT_SETTINGS, STORAGE_SHORTCUTS, STORAGE_TUNNELS, VKEY_SECRET } from './service'
import type { NpcDeps, NpcChildHandle, NpcPrivateFile, NpcSpawnSpec } from './npc'
import type { PairRunResult, PairRunner } from './pair'
import { DEFAULT_LEGACY_CONFIG_PATH, parsePsOutput } from './legacy'
import type {
  ExposeOrcaInput,
  SettingsView,
  ShortcutInput,
  ShortcutRecord,
  ToggleTunnelInput,
  TunnelInput,
  TunnelRecord
} from './protocol'
import type { Snapshot } from './protocol'
import './protocol'

const STORAGE_RUNTIME = 'nps.runtime'

interface RuntimeRecord {
  pid?: number
  confDir?: string
  binary?: string
  activeTunnelIds?: string[]
  startedAt?: number
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : null
}

/** 生产 spawn 实现：把 child_process 的 ChildProcess 适配成 NpcChildHandle。 */
function realSpawn(spec: NpcSpawnSpec): NpcChildHandle {
  const child = spawn(spec.binary, spec.args, { stdio: ['ignore', 'pipe', 'pipe'], env: spec.env })
  return {
    pid: child.pid ?? null,
    onStdout: (handler) => child.stdout?.on('data', (chunk: Buffer) => handler(chunk.toString('utf8'))),
    onStderr: (handler) => child.stderr?.on('data', (chunk: Buffer) => handler(chunk.toString('utf8'))),
    onExit: (handler) => child.on('exit', (code, signal) => handler(code, signal)),
    onError: (handler) => child.on('error', (error) => handler(error)),
    kill: (signal) => {
      try {
        child.kill(signal)
      } catch {
        // 进程已退出
      }
    },
    isExited: () => child.exitCode !== null || child.signalCode !== null
  }
}

/** 私有目录 + 0600 配置文件。 */
async function writePrivateConfig(content: string): Promise<NpcPrivateFile> {
  const dir = await mkdtemp(join(tmpdir(), 'orca-nps-'))
  await chmod(dir, 0o700).catch(() => {})
  const path = join(dir, 'npc.conf')
  await writeFile(path, content, { encoding: 'utf8', mode: 0o600 })
  await chmod(path, 0o600).catch(() => {})
  return { dir, path }
}

async function removePrivateConfig(dir: string): Promise<void> {
  await rm(dir, { recursive: true, force: true }).catch(() => {})
}

function probePort(host: string, port: number, timeoutMs = 1200): Promise<boolean> {
  return new Promise((resolve) => {
    const socket = connect({ host, port })
    let settled = false
    const done = (value: boolean): void => {
      if (settled) return
      settled = true
      socket.destroy()
      resolve(value)
    }
    socket.setTimeout(timeoutMs)
    socket.once('connect', () => done(true))
    socket.once('timeout', () => done(false))
    socket.once('error', () => done(false))
  })
}

async function fileExists(path: string): Promise<boolean> {
  if (!path) return false
  try {
    await access(path, fsConstants.X_OK)
    return true
  } catch {
    try {
      await access(path, fsConstants.F_OK)
      return true
    } catch {
      return false
    }
  }
}

/** 解析 orca CLI 命令：显式设置 > ORCA_CLI_COMMAND > PATH 里的 orca。 */
export function resolveOrcaCommand(settings: SettingsView, env: Record<string, string | undefined> = process.env): string {
  const explicit = (settings.orcaBinary || '').trim()
  if (explicit) return explicit
  const fromEnv = (env.ORCA_CLI_COMMAND || '').trim()
  if (fromEnv) return fromEnv
  return 'orca'
}

/**
 * 生产 `orca pair` 实现：统一加 `--environment local`，只操作本机 Orca，
 * 不跟随 ORCA_ENVIRONMENT / ORCA_PAIRING_CODE 等环境选择到其它已配对服务器。
 */
function makeRunPair(binary: () => Promise<string>): PairRunner {
  return async (args, options) =>
    new Promise<PairRunResult>((resolve) => {
      void binary()
        .then((bin) => {
          // 不注入任何 vkey；只操作本机环境，剔除可能把 CLI 引到其它已配对服务器的环境变量。
          const env: Record<string, string | undefined> = { ...process.env }
          delete env.ORCA_ENVIRONMENT
          delete env.ORCA_PAIRING_CODE
          const child = spawn(bin, ['pair', '--environment', 'local', ...args], {
            stdio: ['ignore', 'pipe', 'pipe'],
            env
          })
          let stdout = ''
          let stderr = ''
          child.stdout?.on('data', (chunk: Buffer) => (stdout += chunk.toString('utf8')))
          child.stderr?.on('data', (chunk: Buffer) => (stderr += chunk.toString('utf8')))
          const timer = setTimeout(() => {
            try {
              child.kill('SIGKILL')
            } catch {
              // ignore
            }
          }, options.timeoutMs)
          child.on('error', (error) => {
            clearTimeout(timer)
            resolve({ code: 127, stdout, stderr: `${stderr}\n${error.message}` })
          })
          child.on('close', (code) => {
            clearTimeout(timer)
            resolve({ code: code ?? 1, stdout, stderr })
          })
        })
        .catch((error: unknown) => {
          resolve({ code: 127, stdout: '', stderr: error instanceof Error ? error.message : String(error) })
        })
    })
}

async function readSettings(orca: OrcaWorkerApi): Promise<SettingsView> {
  const raw = (await orca.settings.get().catch(() => ({}))) as Record<string, unknown>
  const str = (key: string, fallback: string): string => (typeof raw[key] === 'string' ? (raw[key] as string) : fallback)
  const int = (key: string, fallback: number): number => (typeof raw[key] === 'number' && Number.isFinite(raw[key]) ? (raw[key] as number) : fallback)
  return {
    npsDomain: str('npsDomain', DEFAULT_SETTINGS.npsDomain) || DEFAULT_SETTINGS.npsDomain,
    bridgePort: int('bridgePort', DEFAULT_SETTINGS.bridgePort),
    npcPath: str('npcPath', DEFAULT_SETTINGS.npcPath) || DEFAULT_SETTINGS.npcPath,
    orcaLocalPort: int('orcaLocalPort', DEFAULT_SETTINGS.orcaLocalPort),
    orcaBinary: str('orcaBinary', DEFAULT_SETTINGS.orcaBinary),
    legacyConfigPath: str('legacyConfigPath', DEFAULT_SETTINGS.legacyConfigPath) || DEFAULT_LEGACY_CONFIG_PATH
  }
}

async function readTunnels(orca: OrcaWorkerApi): Promise<TunnelRecord[]> {
  const value = await orca.storage.get(STORAGE_TUNNELS)
  if (!Array.isArray(value)) return []
  const out: TunnelRecord[] = []
  for (const item of value) {
    const record = asRecord(item)
    if (!record) continue
    const tunnel: TunnelRecord = {
      id: String(record.id ?? ''),
      name: String(record.name ?? ''),
      localHost: String(record.localHost ?? '127.0.0.1'),
      localPort: Number(record.localPort ?? 0),
      serverPort: Number(record.serverPort ?? 0),
      enabled: record.enabled !== false,
      createdAt: Number(record.createdAt ?? 0),
      updatedAt: Number(record.updatedAt ?? 0)
    }
    if (tunnel.id && tunnel.serverPort > 0) out.push(tunnel)
  }
  return out
}

async function readShortcuts(orca: OrcaWorkerApi): Promise<ShortcutRecord[]> {
  const value = await orca.storage.get(STORAGE_SHORTCUTS)
  if (!Array.isArray(value)) return []
  const out: ShortcutRecord[] = []
  for (const item of value) {
    const record = asRecord(item)
    if (!record) continue
    const shortcut: ShortcutRecord = {
      id: String(record.id ?? ''),
      title: String(record.title ?? ''),
      url: String(record.url ?? ''),
      description: String(record.description ?? ''),
      enabled: record.enabled !== false,
      order: Number(record.order ?? 0),
      createdAt: Number(record.createdAt ?? 0),
      updatedAt: Number(record.updatedAt ?? 0)
    }
    if (shortcut.id && shortcut.url) out.push(shortcut)
  }
  return out
}

/** 清理上个 worker 遗留、属于本插件的 npc 孤儿进程（据 confDir 校验命令行，避免误杀）。 */
async function cleanupOrphan(orca: OrcaWorkerApi): Promise<void> {
  const value = await orca.storage.get(STORAGE_RUNTIME).catch(() => null)
  const record = asRecord(value) as RuntimeRecord | null
  if (!record) return
  const pid = record.pid
  const confDir = record.confDir
  if (pid && confDir) {
    try {
      const command = await new Promise<string>((resolve) => {
        execFile('ps', ['-p', String(pid), '-o', 'command='], { timeout: 3000 }, (error, stdout) => {
          resolve(error ? '' : stdout)
        })
      })
      // 只有命令行里确实带我们的私有 confDir 才杀，避免 pid 复用误杀无关进程。
      if (command.includes(confDir)) {
        await terminate(pid)
        orca.log(`[orca-nps-remote] 已清理上个 worker 遗留的 npc（pid ${pid}）`)
      }
    } catch {
      // ignore
    }
  }
  // 无论进程是否还在，都把上轮私有配置目录删掉（里面含 vkey），不在磁盘上留凭据。
  if (confDir) await rm(confDir, { recursive: true, force: true }).catch(() => {})
  await orca.storage.delete(STORAGE_RUNTIME).catch(() => {})
}

/** 先 SIGTERM，短暂等待，仍在就 SIGKILL。 */
async function terminate(pid: number): Promise<void> {
  try {
    process.kill(pid, 'SIGTERM')
  } catch {
    return
  }
  for (let i = 0; i < 20; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 50))
    try {
      process.kill(pid, 0)
    } catch {
      return
    }
  }
  try {
    process.kill(pid, 'SIGKILL')
  } catch {
    // ignore
  }
}

export function createService(orca: OrcaWorkerApi): NpsService {
  const npcDeps: NpcDeps = {
    spawn: realSpawn,
    writePrivateConfig,
    removePrivateConfig,
    // deactivate 最多等 2 秒；停止超时设短些，保证 SIGTERM → SIGKILL → 删配置能在预算内完成。
    killTimeoutMs: 1200,
    log: (message) => orca.log(message),
    onRuntime: (record) => {
      // 记录运行时 pid / 私有 confDir，供下次 worker 启动时识别并清理孤儿进程；
      // 停掉后写 null（删掉记录）。这里只存路径与 pid，绝不含 vkey。
      const write = record.pid && record.confDir
        ? orca.storage.set(STORAGE_RUNTIME, { pid: record.pid, confDir: record.confDir } as unknown as JsonValue)
        : orca.storage.delete(STORAGE_RUNTIME)
      void write.catch(() => {})
    }
  }
  const service = new NpsService({
    getSettings: () => readSettings(orca),
    getVkey: async () => (await orca.secrets.get(VKEY_SECRET).catch(() => null)) ?? '',
    setVkey: async (vkey) => {
      await orca.secrets.set(VKEY_SECRET, vkey)
    },
    deleteVkey: async () => {
      await orca.secrets.delete(VKEY_SECRET)
    },
    readTunnels: () => readTunnels(orca),
    writeTunnels: async (tunnels) => {
      await orca.storage.set(STORAGE_TUNNELS, tunnels as unknown as JsonValue)
    },
    readShortcuts: () => readShortcuts(orca),
    writeShortcuts: async (shortcuts) => {
      await orca.storage.set(STORAGE_SHORTCUTS, shortcuts as unknown as JsonValue)
    },
    probePort,
    fileExists,
    npcDeps,
    runPair: makeRunPair(async () => resolveOrcaCommand(await readSettings(orca))),
    // 仅在主人点击导入时读取 DSH config.json（UTF-8 文本；原始内容不外传、不记日志）。
    readLegacyConfig: (path) => readFile(path, { encoding: 'utf8' }),
    // 用 ps 列出全部进程的 pid + 命令行（不依赖固定 pid）；只在快照/停止时按需扫描。
    listProcesses: () =>
      new Promise((resolve, reject) => {
        execFile('ps', ['-axo', 'pid=,command='], { timeout: 4000, maxBuffer: 4 * 1024 * 1024 }, (error, stdout) => {
          if (error) reject(error)
          else resolve(parsePsOutput(stdout))
        })
      }),
    signalProcess: (pid, signal) => {
      process.kill(pid, signal)
    },
    isProcessAlive: (pid) => {
      try {
        process.kill(pid, 0)
        return true
      } catch (error) {
        // EPERM = 进程存在但无权限发信号
        return (error as NodeJS.ErrnoException | undefined)?.code === 'EPERM'
      }
    },
    log: (message) => orca.log(message),
    onChange: () => {
      const refresh = debounceBroadcast(orca, service)
      refresh()
    }
  })
  return service
}

function debounceBroadcast(orca: OrcaWorkerApi, service: NpsService): () => void {
  let pending: ReturnType<typeof setTimeout> | null = null
  return () => {
    if (pending) return
    pending = setTimeout(() => {
      pending = null
      void service.snapshot({ probe: false }).then((snapshot) => {
        try {
          orca.panels.post('nps.snapshot', snapshot)
        } catch {
          // 面板没开时 post 会失败，无妨。
        }
      })
    }, 250)
  }
}

let activeService: NpsService | null = null

export default function activate(orca: OrcaWorkerApi): void {
  const service = createService(orca)
  activeService = service

  // 清理上个 worker 的遗留 npc（只杀命令行匹配我们 confDir 的），不自动连公网。
  void cleanupOrphan(orca).catch(() => {})

  const broadcast = async (probe = false): Promise<Snapshot> => {
    const snapshot = await service.snapshot({ probe })
    try {
      orca.panels.post('nps.snapshot', snapshot)
    } catch {
      // 面板没开时忽略
    }
    return snapshot
  }

  orca.panels.handle('nps.saveVkey', ({ vkey }) => service.saveVkey(vkey))
  orca.panels.handle('nps.clearVkey', () => service.clearVkey())
  orca.panels.handle('nps.snapshot', (input) => broadcast(Boolean(input?.probe)))
  orca.panels.handle('nps.saveTunnel', async (input: TunnelInput) => {
    const result = await service.saveTunnel(input)
    await broadcast().catch(() => {})
    return result
  })
  orca.panels.handle('nps.deleteTunnel', async (input) => {
    const result = await service.deleteTunnel(input)
    await broadcast().catch(() => {})
    return result
  })
  orca.panels.handle('nps.toggleTunnel', async (input: ToggleTunnelInput) => {
    const result = await service.toggleTunnel(input)
    await broadcast().catch(() => {})
    return result
  })
  orca.panels.handle('nps.startNpc', async () => {
    const result = await service.startNpc()
    await broadcast().catch(() => {})
    return result
  })
  orca.panels.handle('nps.stopNpc', async () => {
    const result = await service.stopNpc()
    await broadcast().catch(() => {})
    return result
  })
  orca.panels.handle('nps.exposeOrca', async (input: ExposeOrcaInput) => {
    const result = await service.exposeOrca(input)
    await broadcast().catch(() => {})
    return result
  })
  orca.panels.handle('nps.generatePairing', () => service.generatePairing())
  orca.panels.handle('nps.orcaConnectPreview', () => service.orcaConnectPreview())
  orca.panels.handle('nps.orcaDevices', () => service.orcaDevices())
  orca.panels.handle('nps.saveShortcut', async (input: ShortcutInput) => {
    const result = await service.saveShortcut(input)
    await broadcast().catch(() => {})
    return result
  })
  orca.panels.handle('nps.deleteShortcut', async (input) => {
    const result = await service.deleteShortcut(input)
    await broadcast().catch(() => {})
    return result
  })
  orca.panels.handle('nps.toggleShortcut', async (input) => {
    const result = await service.toggleShortcut(input)
    await broadcast().catch(() => {})
    return result
  })
  orca.panels.handle('nps.moveShortcut', async (input) => {
    const result = await service.moveShortcut(input)
    await broadcast().catch(() => {})
    return result
  })
  orca.panels.handle('nps.getShortcutUrl', (input) => service.getShortcutUrl(input))
  orca.panels.handle('nps.importLegacy', async () => {
    const result = await service.importLegacy()
    await broadcast().catch(() => {})
    return result
  })
  orca.panels.handle('nps.stopLegacyNpc', async () => {
    const result = await service.stopLegacyNpc()
    await broadcast().catch(() => {})
    return result
  })
  orca.panels.handle('nps.health', () => service.health())

  // 设置（域名 / bridge 端口 / npc 路径 / Orca 端口）在设置页改动后，刷新快照给面板。
  try {
    orca.settings.onDidChange(() => {
      void broadcast().catch(() => {})
    })
  } catch {
    // 某些宿主/测试可能没提供 onDidChange
  }

  orca.log('[orca-nps-remote] worker activated')
}

/** Orca 停止 worker 时调用（最多等 2 秒）：优雅关闭本插件的 npc。 */
export async function deactivate(): Promise<void> {
  if (activeService) {
    await activeService.shutdown().catch(() => {})
    activeService = null
  }
}
