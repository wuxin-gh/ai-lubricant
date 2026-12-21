// Orca 插件 worker 入口：把 `orca` 宿主 API 接到 StudioService 的注入点上。
//
// 存储分工：
//   * ModelScope 访问令牌 → orca.secrets（加密文件，不落插件 storage，也不落仓库）；
//   * 账号缓存、创空间账本（网关令牌、ttyd 密码、配对码、备注）、日志 → orca.storage（插件私有目录）；
//   * 设置项（刷新间隔、自动唤醒、发行包地址…）→ orca.settings（manifest 声明的 contributes.settings）。
import type { JsonValue, OrcaWorkerApi } from 'orca/worker'
import { fetchHttp, type HttpFn } from './modelscope'
import { StudioService, STORAGE_ACCOUNT, MS_TOKEN_SECRET, DEFAULT_SETTINGS, type AccountRecord, type LogBook, type SecretStore, type StudioBook } from './service'
import type { CreateStudioInput, LogsInput, PluginSettingsView, Snapshot, StudioActionInput } from './protocol'
import './protocol'

const STORAGE_STUDIOS_KEY = 'studios.book'
const STORAGE_LOGS_KEY = 'studios.logs'

export interface WorkerOverrides {
  http?: HttpFn
  now?: () => number
  randomSuffix?: () => string
}

function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function numberSetting(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback
}

export function createService(orca: OrcaWorkerApi, overrides: WorkerOverrides = {}): StudioService {
  const secretsStore: SecretStore = {
    get: async (key) => {
      const value = await orca.secrets.get(key)
      return typeof value === 'string' ? value : null
    },
    set: async (key, value) => {
      await orca.secrets.set(key, value)
    },
    delete: async (key) => {
      await orca.secrets.delete(key)
    }
  }
  const readObject = async <T>(key: string, fallback: T): Promise<T> => {
    const value = await orca.storage.get(key)
    return isObject(value) ? (value as T) : fallback
  }
  const service = new StudioService({
    http: overrides.http ?? fetchHttp,
    getMsToken: async () => (await secretsStore.get(MS_TOKEN_SECRET)) ?? '',
    setMsToken: async (token) => {
      if (token) await secretsStore.set(MS_TOKEN_SECRET, token)
      else await secretsStore.delete(MS_TOKEN_SECRET)
    },
    secrets: secretsStore,
    readAccount: async () => {
      const value = await orca.storage.get(STORAGE_ACCOUNT)
      return isObject(value) && typeof value.owner === 'string' ? (value as unknown as AccountRecord) : null
    },
    writeAccount: async (record) => {
      if (record) await orca.storage.set(STORAGE_ACCOUNT, record as unknown as JsonValue)
      else await orca.storage.delete(STORAGE_ACCOUNT)
    },
    readBook: () => readObject<StudioBook>(STORAGE_STUDIOS_KEY, {}),
    writeBook: async (book) => {
      await orca.storage.set(STORAGE_STUDIOS_KEY, book as unknown as JsonValue)
    },
    readLogs: () => readObject<LogBook>(STORAGE_LOGS_KEY, {}),
    writeLogs: async (logs) => {
      await orca.storage.set(STORAGE_LOGS_KEY, logs as unknown as JsonValue)
    },
    getSettings: () => settingsView(orca),
    renderOptions: async () => {
      const settings = await settingsView(orca)
      return {
        orcaRuntimeUrl: settings.orcaRuntimeUrl || undefined,
        orcaRuntimeVersion: settings.orcaRuntimeVersion || undefined,
        orcaRuntimeSha256: settings.orcaRuntimeSha256 || undefined,
        ttydUrl: settings.ttydUrl || undefined
      }
    },
    allowPublic: async () => (await settingsView(orca)).allowPublic,
    now: overrides.now,
    randomSuffix: overrides.randomSuffix,
    log: (message) => orca.log(message),
    onChange: () => {
      // 服务每次改账本/任务状态都会调这里：顺手把最新快照推给面板（有面板时），
      // 让「部署中」的进度不用等轮询间隔就能跟上。
      const refresh = debounceBroadcast(orca, service)
      refresh()
    }
  })
  return service
}

/** 快照变更后延迟一帧再推：连续变更（建空间 → 推仓库 → 写密文 → deploy）合并成一次 post。 */
function debounceBroadcast(orca: OrcaWorkerApi, service: StudioService): () => void {
  let pending: ReturnType<typeof setTimeout> | null = null
  return () => {
    if (pending) return
    pending = setTimeout(() => {
      pending = null
      void service.snapshot({ refresh: false }).then((snapshot) => {
        try {
          orca.panels.post('studio.snapshot', snapshot)
        } catch {
          // 面板没开时 post 会失败，无妨。
        }
      })
    }, 250)
  }
}

export async function settingsView(orca: OrcaWorkerApi): Promise<PluginSettingsView> {
  const raw = (await orca.settings.get().catch(() => ({}))) as Record<string, unknown>
  const visibility = raw.defaultVisibility === 'public' || raw.defaultVisibility === 'private' ? raw.defaultVisibility : 'protected'
  const template =
    raw.defaultTemplate === 'ttyd' || raw.defaultTemplate === 'both'
      ? raw.defaultTemplate
      : raw.defaultTemplate === 'orca'
        ? 'orca'
        : DEFAULT_SETTINGS.defaultTemplate
  return {
    refreshIntervalSec: Math.max(15, Math.min(600, numberSetting(raw.refreshIntervalSec, DEFAULT_SETTINGS.refreshIntervalSec))),
    autoWake: raw.autoWake !== false,
    wakeCooldownSec: Math.max(60, Math.min(3600, numberSetting(raw.wakeCooldownSec, DEFAULT_SETTINGS.wakeCooldownSec))),
    allowPublic: raw.allowPublic === true,
    defaultTemplate: template,
    defaultVisibility: visibility,
    orcaRuntimeUrl: typeof raw.orcaRuntimeUrl === 'string' ? raw.orcaRuntimeUrl : '',
    orcaRuntimeVersion: typeof raw.orcaRuntimeVersion === 'string' ? raw.orcaRuntimeVersion : '',
    orcaRuntimeSha256: typeof raw.orcaRuntimeSha256 === 'string' ? raw.orcaRuntimeSha256 : '',
    ttydUrl: typeof raw.ttydUrl === 'string' ? raw.ttydUrl : ''
  }
}

export default function activate(orca: OrcaWorkerApi): void {
  const service = createService(orca)

  const broadcast = async (refresh = false): Promise<Snapshot> => {
    const snapshot = await service.snapshot({ refresh })
    try {
      orca.panels.post('studio.snapshot', snapshot)
    } catch {
      // 面板没开时 post 会失败，无妨。
    }
    return snapshot
  }

  orca.panels.handle('studio.saveToken', ({ token }) => service.saveToken(token))
  orca.panels.handle('studio.clearToken', () => service.clearToken())
  orca.panels.handle('studio.snapshot', async (input) => broadcast(Boolean(input?.refresh)))
  orca.panels.handle('studio.hardware', () => service.hardware())
  orca.panels.handle('studio.create', async (input: CreateStudioInput) => {
    const result = await service.createAndDeploy(input)
    await broadcast(true).catch(() => {})
    if (result.ok) {
      // 面板请求不能等几分钟的构建，所以等 Running 这一步放后台跑，状态由轮询自然跟上。
      const token = await service.token().catch(() => '')
      if (token) {
        void service.waitForDeployed(result.owner, result.name, token).catch(() => {})
      }
    }
    return result
  })
  orca.panels.handle('studio.deploy', async (input: StudioActionInput) => {
    const result = await service.deployNow(input)
    await broadcast(true).catch(() => {})
    return result
  })
  orca.panels.handle('studio.stop', async (input: StudioActionInput) => {
    const result = await service.stopNow(input)
    await broadcast(true).catch(() => {})
    return result
  })
  orca.panels.handle('studio.rotateToken', async (input: StudioActionInput) => {
    const result = await service.rotateToken(input)
    await broadcast(true).catch(() => {})
    return result
  })
  orca.panels.handle('studio.logs', (input: LogsInput) => service.logs(input))
  orca.panels.handle('studio.access', (input: StudioActionInput) => service.access(input))
  orca.panels.handle('studio.settings', () => settingsView(orca))

  orca.log('[modelscope-studio] worker activated')
}
