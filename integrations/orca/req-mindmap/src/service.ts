// Worker 侧服务：配置读取、只读数据库缓存（mtime + WAL + TTL）、错误封装与请求分发。
import { readFileSync, statSync } from 'node:fs'
import { DbOpenError, fileInfoOf, openWorkbench } from './db.ts'
import type { StoreAdapter } from './db.ts'
import { buildModel, ModelError, parseTaxonomy } from './model.ts'
import type { ReqModelIndex } from './model.ts'
import type {
  DbInfo,
  DetailInput,
  ErrorInfo,
  SearchInput,
  SearchOutput,
  StatsInput,
  StatsOutput,
  TreeChildrenInput,
  TreeChildrenOutput,
  TreeRootOutput
} from './protocol.ts'

export const DEFAULT_DB_PATH = '/Users/wuxin/Desktop/work/repos/dsh-qa/data/workbench.db'
export const DEFAULT_TAXONOMY_PATH = '/Users/wuxin/Desktop/work/docs/requirements/taxonomy.json'

const CACHE_TTL_MS = 30_000
const ERROR_CACHE_TTL_MS = 1_000

export interface ServiceConfig {
  dbPath: string
  taxonomyPath: string
}

export class ServiceError extends Error {
  readonly info: ErrorInfo
  constructor(info: ErrorInfo) {
    super(info.message)
    this.name = 'ServiceError'
    this.info = info
  }
}

interface Loaded {
  sig: string
  adapter: StoreAdapter
  model: ReqModelIndex
  db: DbInfo
  loadedAt: number
}

function statSig(path: string): string {
  try {
    const st = statSync(path)
    return `${st.size}:${st.mtimeMs}`
  } catch {
    return 'missing'
  }
}

function configSignature(cfg: ServiceConfig): string {
  const info = fileInfoOf(cfg.dbPath)
  return [
    cfg.dbPath,
    info.exists ? 1 : 0,
    info.sizeBytes,
    info.mtimeMs,
    info.walSizeBytes,
    info.walMtimeMs,
    cfg.taxonomyPath,
    statSig(cfg.taxonomyPath)
  ].join('|')
}

function readTaxonomyText(path: string): string | null {
  const p = (path || '').trim()
  if (!p) return null
  try {
    return readFileSync(p, 'utf8')
  } catch {
    return null
  }
}

function toErrorInfo(err: unknown, dbPath: string): ErrorInfo {
  if (err instanceof ServiceError) return err.info
  if (err instanceof DbOpenError) {
    return { code: err.code, message: err.message, dbPath: err.dbPath, ...(err.detail ? { detail: err.detail } : {}) }
  }
  if (err instanceof ModelError) return err.errorInfo
  const message = err instanceof Error ? err.message : String(err)
  return { code: 'unknown', message: `请求处理失败：${message}`, dbPath }
}

export class MindmapService {
  private loaded: Loaded | null = null
  private lastFailure: { sig: string; info: ErrorInfo; at: number } | null = null
  private readonly getConfig: () => Promise<ServiceConfig>

  constructor(getConfig: () => Promise<ServiceConfig>) {
    this.getConfig = getConfig
  }

  close(): void {
    if (this.loaded) {
      this.loaded.adapter.close()
      this.loaded = null
    }
  }

  private async ensure(force = false): Promise<Loaded> {
    const cfg = await this.getConfig()
    const sig = configSignature(cfg)
    const now = Date.now()
    if (!force && this.loaded && this.loaded.sig === sig && now - this.loaded.loadedAt < CACHE_TTL_MS) {
      return this.loaded
    }
    if (!force && !this.loaded && this.lastFailure && this.lastFailure.sig === sig && now - this.lastFailure.at < ERROR_CACHE_TTL_MS) {
      throw new ServiceError(this.lastFailure.info)
    }
    if (this.loaded) {
      this.loaded.adapter.close()
      this.loaded = null
    }
    const t0 = now
    let adapter: StoreAdapter | null = null
    try {
      adapter = await openWorkbench(cfg.dbPath)
      let raw
      try {
        raw = adapter.loadAll()
      } catch (err) {
        throw new DbOpenError(
          'db_query_failed',
          `读取数据库失败（表结构可能不匹配）：${cfg.dbPath}`,
          cfg.dbPath,
          err instanceof Error ? err.message : String(err)
        )
      }
      const taxText = readTaxonomyText(cfg.taxonomyPath)
      const subIds = new Set(raw.hierarchy.filter((h) => h.level === 'submodule').map((h) => h.id))
      const taxonomy = parseTaxonomy(taxText, subIds)
      const model = buildModel(raw, taxonomy)
      const pathInfo = fileInfoOf(cfg.dbPath)
      const loadedAt = Date.now()
      const db: DbInfo = {
        path: cfg.dbPath,
        exists: pathInfo.exists || adapter.info.exists,
        sizeBytes: adapter.info.sizeBytes || pathInfo.sizeBytes,
        mtimeMs: adapter.info.mtimeMs || pathInfo.mtimeMs,
        walSizeBytes: adapter.info.walSizeBytes || pathInfo.walSizeBytes,
        snapshot: adapter.snapshot,
        driver: adapter.driver,
        taxonomyPath: cfg.taxonomyPath,
        taxonomyLoaded: taxonomy.loaded,
        loadedAt,
        loadMs: loadedAt - t0
      }
      const loaded: Loaded = { sig, adapter, model, db, loadedAt }
      this.loaded = loaded
      this.lastFailure = null
      return loaded
    } catch (err) {
      try {
        adapter?.close()
      } catch {
        /* ignore */
      }
      const info = err instanceof DbOpenError ? toErrorInfo(err, cfg.dbPath) : toErrorInfo(err, cfg.dbPath)
      if (err instanceof DbOpenError) {
        this.lastFailure = { sig, info, at: Date.now() }
        throw new ServiceError(info)
      }
      this.lastFailure = { sig, info, at: Date.now() }
      throw new ServiceError(info)
    }
  }

  async stats(input?: StatsInput): Promise<StatsOutput> {
    try {
      const loaded = await this.ensure(Boolean(input?.refresh))
      return { ok: true, ...loaded.model.statsData(loaded.db) }
    } catch (err) {
      return { ok: false, error: toErrorInfo(err, (await this.safeDbPath()) ?? DEFAULT_DB_PATH) }
    }
  }

  async treeRoot(): Promise<TreeRootOutput> {
    try {
      const loaded = await this.ensure(false)
      return {
        ok: true,
        root: loaded.model.rootSummary(),
        children: loaded.model.childrenOf('root', loaded.adapter),
        db: loaded.db,
        generatedAt: Date.now()
      }
    } catch (err) {
      return { ok: false, error: toErrorInfo(err, (await this.safeDbPath()) ?? DEFAULT_DB_PATH) }
    }
  }

  async treeChildren(input: TreeChildrenInput): Promise<TreeChildrenOutput> {
    const id = typeof input?.id === 'string' ? input.id : ''
    if (!id) return { ok: false, error: { code: 'invalid_request', message: '缺少节点 id' } }
    try {
      const loaded = await this.ensure(false)
      const children = loaded.model.childrenOf(id, loaded.adapter)
      return { ok: true, id, children, total: children.length }
    } catch (err) {
      return { ok: false, error: toErrorInfo(err, (await this.safeDbPath()) ?? DEFAULT_DB_PATH) }
    }
  }

  async nodeDetail(input: DetailInput): Promise<import('./protocol.ts').DetailOutput> {
    const id = typeof input?.id === 'string' ? input.id : ''
    if (!id) return { ok: false, error: { code: 'invalid_request', message: '缺少节点 id' } }
    try {
      const loaded = await this.ensure(false)
      const detail = loaded.model.detail(id, loaded.adapter)
      return { ok: true, detail }
    } catch (err) {
      return { ok: false, error: toErrorInfo(err, (await this.safeDbPath()) ?? DEFAULT_DB_PATH) }
    }
  }

  async search(input: SearchInput): Promise<SearchOutput> {
    try {
      const loaded = await this.ensure(false)
      const q = typeof input?.q === 'string' ? input.q : ''
      const res = loaded.model.search(q, input?.limit)
      return { ok: true, ...res }
    } catch (err) {
      return { ok: false, error: toErrorInfo(err, (await this.safeDbPath()) ?? DEFAULT_DB_PATH) }
    }
  }

  private async safeDbPath(): Promise<string | undefined> {
    try {
      return (await this.getConfig()).dbPath
    } catch {
      return undefined
    }
  }
}
