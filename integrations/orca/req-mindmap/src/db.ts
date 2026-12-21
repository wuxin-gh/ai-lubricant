// 只读访问 workbench.db 的适配层。
// - 优先使用 Node 内置 node:sqlite 的 DatabaseSync（readOnly: true）；
// - 若 Orca worker 的 Node 运行时没有 node:sqlite，则回退到系统 sqlite3 CLI（-readonly）；
// - 若只读直连失败，再把 db + wal + shm 复制到临时目录做只读快照后打开；
// - 任何情况下都不会写入 / 迁移 / 删除原库或其备份文件。
import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { copyFileSync, existsSync, mkdirSync, readdirSync, rmSync, statSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { basename, join } from 'node:path'

export interface RawHierarchyRow {
  id: string
  parent_id: string | null
  level: string
  name: string
  sort: number
  source: string
  ref: string
}

export interface RawTcSummaryRow {
  case_id: string
  title: string
  priority: string
  execution_mode: string
  status: string
  parent_tree_id: string
  test_point: string
  coverage_type: string
}

export type RawTcFullRow = RawTcSummaryRow & {
  project_id: string
  case_type: string
  level: string
  priority_reason: string
  design_method: string
  environment: string
  preconditions: string
  test_data_valid: string
  test_data_invalid: string
  test_data_boundary: string
  test_data_special: string
  steps_json: string
  expected_functional: string
  expected_data: string
  expected_ui: string
  expected_message: string
  expected_state: string
  postconditions: string
  risks: string
  spec_id: string
  fr_id: string
  req_ids: string
  suite: string
  suite_title: string
  system: string
  module: string
  module_name: string
  sub_module: string
  source_type: string
}

export interface RawTpRow {
  tp_id: string
  parent_id: string
  ac_id: string
  endpoint: string
  endpoint_norm: string
  tp_type: string
  type_norm: string
  trigger: string
  sample_data: string
  expected: string
  basis: string
  basis_type: string
  failure_impact: string
  source: string
}

export interface RawCountRow {
  key: string
  count: number
}

export interface RawStoreData {
  hierarchy: RawHierarchyRow[]
  specs: { key: string; data: string }[]
  reqs: { key: string; data: string }[]
  tcRows: RawTcSummaryRow[]
  tcCountByParent: Map<string, number>
  tpCountByAc: Map<string, number>
  tcStatus: RawCountRow[]
  tcPriority: RawCountRow[]
  tcExecution: RawCountRow[]
  tcMounted: { spec: number; req: number; total: number }
  tpMounted: { ac: number; req: number; total: number }
}

export interface StoreFileInfo {
  path: string
  exists: boolean
  sizeBytes: number
  mtimeMs: number
  walSizeBytes: number
  walMtimeMs: number
}

export interface StoreAdapter {
  driver: 'node:sqlite' | 'sqlite3-cli'
  snapshot: boolean
  info: StoreFileInfo
  loadAll(): RawStoreData
  testcasesByParent(parentId: string): RawTcSummaryRow[]
  testcase(caseId: string): RawTcFullRow | undefined
  testpointsByAc(acId: string): RawTpRow[]
  testpoint(tpId: string): RawTpRow | undefined
  close(): void
}

export class DbOpenError extends Error {
  readonly code: 'db_missing' | 'db_open_failed' | 'db_query_failed'
  readonly dbPath: string
  readonly detail?: string
  constructor(code: DbOpenError['code'], message: string, dbPath: string, detail?: string) {
    super(message)
    this.name = 'DbOpenError'
    this.code = code
    this.dbPath = dbPath
    this.detail = detail
  }
}

const SAFE_ID = /^[A-Za-z0-9_.\-/]+$/

function assertSafeId(value: string, label: string): string {
  if (!SAFE_ID.test(value)) throw new Error(`invalid ${label}: ${JSON.stringify(value)}`)
  return value
}

function sqlString(value: string): string {
  return `'${value.replace(/'/g, "''")}'`
}

export function fileInfoOf(dbPath: string): StoreFileInfo {
  let sizeBytes = 0
  let mtimeMs = 0
  let walSizeBytes = 0
  let walMtimeMs = 0
  let exists = false
  try {
    const st = statSync(dbPath)
    exists = st.isFile()
    sizeBytes = st.size
    mtimeMs = st.mtimeMs
  } catch {
    exists = false
  }
  try {
    const wst = statSync(dbPath + '-wal')
    walSizeBytes = wst.size
    walMtimeMs = wst.mtimeMs
  } catch {
    walSizeBytes = 0
    walMtimeMs = 0
  }
  return { path: dbPath, exists, sizeBytes, mtimeMs, walSizeBytes, walMtimeMs }
}

function plainRow<T>(row: unknown): T {
  return { ...(row as Record<string, unknown>) } as T
}

const TC_SUMMARY_COLUMNS =
  'case_id, title, priority, execution_mode, status, parent_tree_id, test_point, coverage_type'
const TC_FULL_COLUMNS = `${TC_SUMMARY_COLUMNS}, project_id, case_type, level, priority_reason, design_method, environment, preconditions, test_data_valid, test_data_invalid, test_data_boundary, test_data_special, steps_json, expected_functional, expected_data, expected_ui, expected_message, expected_state, postconditions, risks, spec_id, fr_id, req_ids, suite, suite_title, system, module, module_name, sub_module, source_type`
const TP_COLUMNS =
  'tp_id, parent_id, ac_id, endpoint, endpoint_norm, tp_type, type_norm, trigger, sample_data, expected, basis, basis_type, failure_impact, source'

function buildLoadResult(
  hierarchy: RawHierarchyRow[],
  specs: { key: string; data: string }[],
  reqs: { key: string; data: string }[],
  tcRows: RawTcSummaryRow[],
  tcCountByParent: Map<string, number>,
  tpCountByAc: Map<string, number>,
  tcStatus: RawCountRow[],
  tcPriority: RawCountRow[],
  tcExecution: RawCountRow[],
  tcMounted: { spec: number; req: number; total: number },
  tpMounted: { ac: number; req: number; total: number }
): RawStoreData {
  return {
    hierarchy,
    specs,
    reqs,
    tcRows,
    tcCountByParent,
    tpCountByAc,
    tcStatus,
    tcPriority,
    tcExecution,
    tcMounted,
    tpMounted
  }
}

// ── node:sqlite adapter ──────────────────────────────────────────────────────

class NodeSqliteAdapter implements StoreAdapter {
  readonly driver = 'node:sqlite' as const
  private readonly db: any
  private readonly stmts = new Map<string, any>()
  readonly info: StoreFileInfo
  readonly snapshot: boolean
  private tcProjectId = ''
  private tpProjectId = ''

  constructor(db: any, info: StoreFileInfo, snapshot: boolean) {
    this.db = db
    this.info = info
    this.snapshot = snapshot
  }

  private stmt(sql: string): any {
    let s = this.stmts.get(sql)
    if (!s) {
      s = this.db.prepare(sql)
      this.stmts.set(sql, s)
    }
    return s
  }

  private all<T>(sql: string, ...params: unknown[]): T[] {
    return (this.stmt(sql).all(...params) as unknown[]).map((r) => plainRow<T>(r))
  }

  private get<T>(sql: string, ...params: unknown[]): T | undefined {
    const row = this.stmt(sql).get(...params)
    return row ? plainRow<T>(row) : undefined
  }

  loadAll(): RawStoreData {
    // 在同一个读事务里读取，保证跨表计数来自同一份已提交快照。
    this.db.exec('BEGIN')
    try {
      this.tcProjectId = this.get<{ project_id: string }>('select project_id from testcase limit 1')?.project_id ?? ''
      this.tpProjectId = this.get<{ project_id: string }>('select project_id from testpoint limit 1')?.project_id ?? ''
      const hierarchy = this.all<RawHierarchyRow>(
        'select id, parent_id, level, name, sort, source, ref from hierarchy order by level, sort, id'
      )
      const specs = this.all<{ key: string; data: string }>(
        "select item_key as key, data from items where kind = 'reqSpecs' order by seq, item_key"
      )
      const reqs = this.all<{ key: string; data: string }>(
        "select item_key as key, data from items where kind = 'requirements' and item_key like 'REQ-%' order by seq, item_key"
      )
      const tcRows = this.all<RawTcSummaryRow>(
        `select ${TC_SUMMARY_COLUMNS} from testcase order by case_id`
      )
      const tcCountByParent = new Map(
        this.all<{ key: string; count: number }>(
          'select parent_tree_id as key, count(*) as count from testcase group by parent_tree_id'
        ).map((r) => [r.key, Number(r.count)])
      )
      const tpCountByAc = new Map(
        this.all<{ key: string; count: number }>(
          'select ac_id as key, count(*) as count from testpoint group by ac_id'
        ).map((r) => [r.key, Number(r.count)])
      )
      const tcStatus = this.all<RawCountRow>('select status as key, count(*) as count from testcase group by status')
      const tcPriority = this.all<RawCountRow>('select priority as key, count(*) as count from testcase group by priority')
      const tcExecution = this.all<RawCountRow>(
        'select execution_mode as key, count(*) as count from testcase group by execution_mode'
      )
      const tm = this.get<{ spec: number; req: number; total: number }>(
        "select sum(case when parent_tree_id like 'SPEC-%' then 1 else 0 end) as spec, sum(case when parent_tree_id like 'REQ-%' then 1 else 0 end) as req, count(*) as total from testcase"
      )
      const pm = this.get<{ ac: number; req: number; total: number }>(
        "select sum(case when ac_id like 'REQ-%' then 0 else 1 end) as ac, sum(case when ac_id like 'REQ-%' then 1 else 0 end) as req, count(*) as total from testpoint"
      )
      this.db.exec('COMMIT')
      return buildLoadResult(
        hierarchy,
        specs,
        reqs,
        tcRows,
        tcCountByParent,
        tpCountByAc,
        tcStatus.map((r) => ({ ...r, count: Number(r.count) })),
        tcPriority.map((r) => ({ ...r, count: Number(r.count) })),
        tcExecution.map((r) => ({ ...r, count: Number(r.count) })),
        { spec: Number(tm?.spec ?? 0), req: Number(tm?.req ?? 0), total: Number(tm?.total ?? 0) },
        { ac: Number(pm?.ac ?? 0), req: Number(pm?.req ?? 0), total: Number(pm?.total ?? 0) }
      )
    } catch (err) {
      try {
        this.db.exec('ROLLBACK')
      } catch {
        /* ignore */
      }
      throw err
    }
  }

  testcasesByParent(parentId: string): RawTcSummaryRow[] {
    // 注意：不要在 SQL 里 order by case_id —— SQLite 会误选 project_id 的唯一索引退化成全项目扫描。
    const rows = this.tcProjectId
      ? this.all<RawTcSummaryRow>(
          `select ${TC_SUMMARY_COLUMNS} from testcase where project_id = ? and parent_tree_id = ?`,
          this.tcProjectId,
          parentId
        )
      : this.all<RawTcSummaryRow>(`select ${TC_SUMMARY_COLUMNS} from testcase where parent_tree_id = ?`, parentId)
    rows.sort((a, b) => a.case_id.localeCompare(b.case_id))
    return rows
  }

  testcase(caseId: string): RawTcFullRow | undefined {
    return this.get<RawTcFullRow>(`select ${TC_FULL_COLUMNS} from testcase where case_id = ?`, caseId)
  }

  testpointsByAc(acId: string): RawTpRow[] {
    const rows = this.tpProjectId
      ? this.all<RawTpRow>(
          `select ${TP_COLUMNS} from testpoint where project_id = ? and ac_id = ?`,
          this.tpProjectId,
          acId
        )
      : this.all<RawTpRow>(`select ${TP_COLUMNS} from testpoint where ac_id = ?`, acId)
    rows.sort((a, b) => a.tp_id.localeCompare(b.tp_id))
    return rows
  }

  testpoint(tpId: string): RawTpRow | undefined {
    return this.get<RawTpRow>(`select ${TP_COLUMNS} from testpoint where tp_id = ?`, tpId)
  }

  close(): void {
    try {
      this.stmts.clear()
      this.db.close()
    } catch {
      /* ignore */
    }
  }
}

// ── sqlite3 CLI adapter (fallback) ───────────────────────────────────────────

class SqliteCliAdapter implements StoreAdapter {
  readonly driver = 'sqlite3-cli' as const
  readonly info: StoreFileInfo
  readonly snapshot: boolean
  private readonly target: string
  private tcProjectId = ''
  private tpProjectId = ''

  constructor(targetFile: string, info: StoreFileInfo, snapshot: boolean) {
    this.target = `file:${targetFile}?mode=ro`
    this.info = info
    this.snapshot = snapshot
  }

  private query<T>(sql: string): T[] {
    const out = execFileSync(
      'sqlite3',
      ['-readonly', '-cmd', '.timeout 3000', '-json', this.target, sql],
      { encoding: 'utf8', maxBuffer: 64 * 1024 * 1024, timeout: 15_000, stdio: ['ignore', 'pipe', 'pipe'] }
    )
    const text = out.trim()
    if (!text) return []
    return JSON.parse(text) as T[]
  }

  loadAll(): RawStoreData {
    this.tcProjectId = this.query<{ project_id: string }>('select project_id from testcase limit 1')[0]?.project_id ?? ''
    this.tpProjectId = this.query<{ project_id: string }>('select project_id from testpoint limit 1')[0]?.project_id ?? ''
    const hierarchy = this.query<RawHierarchyRow>(
      'select id, parent_id, level, name, sort, source, ref from hierarchy order by level, sort, id'
    )
    const specs = this.query<{ key: string; data: string }>(
      "select item_key as key, data from items where kind = 'reqSpecs' order by seq, item_key"
    )
    const reqs = this.query<{ key: string; data: string }>(
      "select item_key as key, data from items where kind = 'requirements' and item_key like 'REQ-%' order by seq, item_key"
    )
    const tcRows = this.query<RawTcSummaryRow>(
      `select ${TC_SUMMARY_COLUMNS} from testcase order by case_id`
    )
    const tcCountByParent = new Map(
      this.query<{ key: string; count: number }>(
        'select parent_tree_id as key, count(*) as count from testcase group by parent_tree_id'
      ).map((r) => [r.key, Number(r.count)])
    )
    const tpCountByAc = new Map(
      this.query<{ key: string; count: number }>(
        'select ac_id as key, count(*) as count from testpoint group by ac_id'
      ).map((r) => [r.key, Number(r.count)])
    )
    const tcStatus = this.query<RawCountRow>('select status as key, count(*) as count from testcase group by status')
    const tcPriority = this.query<RawCountRow>('select priority as key, count(*) as count from testcase group by priority')
    const tcExecution = this.query<RawCountRow>(
      'select execution_mode as key, count(*) as count from testcase group by execution_mode'
    )
    const tm = this.query<{ spec: number; req: number; total: number }>(
      "select sum(case when parent_tree_id like 'SPEC-%' then 1 else 0 end) as spec, sum(case when parent_tree_id like 'REQ-%' then 1 else 0 end) as req, count(*) as total from testcase"
    )[0]
    const pm = this.query<{ ac: number; req: number; total: number }>(
      "select sum(case when ac_id like 'REQ-%' then 0 else 1 end) as ac, sum(case when ac_id like 'REQ-%' then 1 else 0 end) as req, count(*) as total from testpoint"
    )[0]
    return buildLoadResult(
      hierarchy,
      specs,
      reqs,
      tcRows,
      tcCountByParent,
      tpCountByAc,
      tcStatus.map((r) => ({ ...r, count: Number(r.count) })),
      tcPriority.map((r) => ({ ...r, count: Number(r.count) })),
      tcExecution.map((r) => ({ ...r, count: Number(r.count) })),
      { spec: Number(tm?.spec ?? 0), req: Number(tm?.req ?? 0), total: Number(tm?.total ?? 0) },
      { ac: Number(pm?.ac ?? 0), req: Number(pm?.req ?? 0), total: Number(pm?.total ?? 0) }
    )
  }

  testcasesByParent(parentId: string): RawTcSummaryRow[] {
    const id = assertSafeId(parentId, 'parentId')
    const where = this.tcProjectId ? `project_id = ${sqlString(this.tcProjectId)} and parent_tree_id = ${sqlString(id)}` : `parent_tree_id = ${sqlString(id)}`
    const rows = this.query<RawTcSummaryRow>(`select ${TC_SUMMARY_COLUMNS} from testcase where ${where}`)
    rows.sort((a, b) => a.case_id.localeCompare(b.case_id))
    return rows
  }

  testcase(caseId: string): RawTcFullRow | undefined {
    const id = assertSafeId(caseId, 'caseId')
    return this.query<RawTcFullRow>(
      `select ${TC_FULL_COLUMNS} from testcase where case_id = ${sqlString(id)}`
    )[0]
  }

  testpointsByAc(acId: string): RawTpRow[] {
    const id = assertSafeId(acId, 'acId')
    const where = this.tpProjectId ? `project_id = ${sqlString(this.tpProjectId)} and ac_id = ${sqlString(id)}` : `ac_id = ${sqlString(id)}`
    const rows = this.query<RawTpRow>(`select ${TP_COLUMNS} from testpoint where ${where}`)
    rows.sort((a, b) => a.tp_id.localeCompare(b.tp_id))
    return rows
  }

  testpoint(tpId: string): RawTpRow | undefined {
    const id = assertSafeId(tpId, 'tpId')
    return this.query<RawTpRow>(`select ${TP_COLUMNS} from testpoint where tp_id = ${sqlString(id)}`)[0]
  }

  close(): void {
    /* CLI spawns per query; nothing to close */
  }
}

// ── 打开数据库（含只读快照回退）──────────────────────────────────────────────

async function importNodeSqlite(): Promise<any | null> {
  try {
    const mod: any = await import('node:sqlite')
    if (mod && typeof mod.DatabaseSync === 'function') return mod
    return null
  } catch {
    return null
  }
}

async function openWithNodeSqlite(file: string, info: StoreFileInfo, snapshot: boolean): Promise<StoreAdapter | null> {
  const mod = await importNodeSqlite()
  if (!mod) return null
  let db: any
  try {
    db = new mod.DatabaseSync(file, { readOnly: true })
    db.exec('PRAGMA busy_timeout = 3000')
    // 触发一次真实读取，确认 WAL / 权限 / 驱动都可用
    const probe = db.prepare('select count(*) as c from items').get()
    if (!probe) throw new Error('empty probe')
    return new NodeSqliteAdapter(db, info, snapshot)
  } catch (err) {
    try {
      db?.close()
    } catch {
      /* ignore */
    }
    return null
  }
}

function openWithCli(file: string, info: StoreFileInfo, snapshot: boolean): StoreAdapter | null {
  try {
    const adapter = new SqliteCliAdapter(file, info, snapshot)
    // 轻量探针：确认 sqlite3 CLI 存在且能只读打开
    const out = execFileSync(
      'sqlite3',
      ['-readonly', '-cmd', '.timeout 3000', '-json', `file:${file}?mode=ro`, 'select count(*) as c from items'],
      { encoding: 'utf8', timeout: 10_000, stdio: ['ignore', 'pipe', 'pipe'] }
    )
    const parsed = JSON.parse(out.trim() || '[]') as { c: number }[]
    if (!parsed.length) return null
    return adapter
  } catch {
    return null
  }
}

function snapshotDirFor(dbPath: string): string {
  const info = fileInfoOf(dbPath)
  const sig = createHash('sha1')
    .update(`${dbPath}|${info.sizeBytes}|${info.mtimeMs}|${info.walSizeBytes}`)
    .digest('hex')
    .slice(0, 16)
  const root = join(tmpdir(), 'req-mindmap-snapshot')
  try {
    mkdirSync(root, { recursive: true })
  } catch {
    /* ignore */
  }
  const dir = join(root, sig)
  const target = join(dir, basename(dbPath))
  if (!existsSync(target) || !existsSync(target + '-wal')) {
    mkdirSync(dir, { recursive: true })
    copyFileSync(dbPath, target)
    for (const suffix of ['-wal', '-shm']) {
      const src = dbPath + suffix
      if (existsSync(src)) copyFileSync(src, target + suffix)
    }
  }
  // 清理一天前的旧快照目录（仅限自己的目录前缀）
  try {
    const cutoff = Date.now() - 24 * 3600 * 1000
    for (const name of readdirSync(root)) {
      if (name === sig) continue
      const p = join(root, name)
      try {
        if (statSync(p).mtimeMs < cutoff) rmSync(p, { recursive: true, force: true })
      } catch {
        /* ignore */
      }
    }
  } catch {
    /* ignore */
  }
  return target
}

async function openSnapshotCopy(dbPath: string): Promise<StoreAdapter | null> {
  let snapFile: string
  try {
    snapFile = snapshotDirFor(dbPath)
  } catch {
    return null
  }
  const snapInfo = fileInfoOf(snapFile)
  const viaNode = await openWithNodeSqlite(snapFile, snapInfo, true)
  if (viaNode) return viaNode
  return openWithCli(snapFile, snapInfo, true)
}

/**
 * 只读打开 workbench.db。原库永远不会被写入；任何写操作都会被 SQLite 只读连接拒绝。
 */
export async function openWorkbench(dbPath: string): Promise<StoreAdapter> {
  const info = fileInfoOf(dbPath)
  if (!info.exists) {
    throw new DbOpenError('db_missing', `数据库不存在：${dbPath}`, dbPath)
  }

  let nodeAvailable = false
  try {
    nodeAvailable = (await importNodeSqlite()) !== null
  } catch {
    nodeAvailable = false
  }

  let adapter: StoreAdapter | null = null
  let lastError: unknown
  if (nodeAvailable) {
    try {
      adapter = await openWithNodeSqlite(dbPath, info, false)
    } catch (err) {
      lastError = err
    }
  }
  if (!adapter) {
    adapter = openWithCli(dbPath, info, false)
  }
  if (!adapter) {
    // 只读直连失败（例如 WAL 共享内存权限不足）：回退到临时目录的只读快照
    adapter = await openSnapshotCopy(dbPath)
  }
  if (!adapter) {
    throw new DbOpenError(
      'db_open_failed',
      `无法只读打开数据库：${dbPath}（node:sqlite ${nodeAvailable ? '可用' : '不可用'}，sqlite3 CLI 回退也失败）`,
      dbPath,
      lastError instanceof Error ? lastError.message : undefined
    )
  }
  return adapter
}
