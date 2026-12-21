// 把 workbench.db 的原始只读数据 + taxonomy.json 映射成内存模型，并提供：
// tree.root / tree.children / node.detail / search / stats 所需的纯数据构建逻辑。
// 该模块不直接访问文件系统（DB 读取在 db.ts，缓存/设置在 service.ts）。
import type {
  AcDetail,
  Badge,
  BadgeTone,
  BrBrief,
  DbInfo,
  Detail,
  DeviceStat,
  DotTone,
  ErrorInfo,
  FrDetail,
  ModuleDetail,
  NodeKind,
  NodeSummary,
  PathItem,
  ReqDetail,
  ReqGroupDetail,
  RootDetail,
  SearchHit,
  SpecDetail,
  StatsData,
  StatsSnapshot,
  StatusCount,
  SubmoduleDetail,
  TcDetail,
  TcStep,
  TcSummary,
  TpDetail,
  TpGroupDetail
} from './protocol.ts'
import type {
  RawHierarchyRow,
  RawStoreData,
  RawTcFullRow,
  RawTcSummaryRow,
  RawTpRow,
  StoreAdapter
} from './db.ts'

// ── 文案与 tone 映射 ────────────────────────────────────────────────────────

const SPEC_STATUS: Record<string, { label: string; tone: BadgeTone }> = {
  draft: { label: '草稿', tone: 'draft' },
  reviewing: { label: '评审中', tone: 'reviewing' },
  'must-blocked': { label: '必须项阻塞', tone: 'blocked' },
  approved: { label: '已通过', tone: 'success' },
  archived: { label: '已归档', tone: 'neutral' }
}
const GATE_STATUS: Record<string, { label: string; tone: BadgeTone }> = {
  'must-pass': { label: '门禁通过', tone: 'success' },
  'must-pass-with-deps': { label: '通过·带依赖', tone: 'warning' },
  'must-blocked': { label: '门禁阻塞', tone: 'blocked' },
  pass: { label: '门禁通过', tone: 'success' },
  pending: { label: '门禁待评审', tone: 'reviewing' }
}
const TIER: Record<string, { label: string; tone: BadgeTone }> = {
  must: { label: '必须', tone: 'must' },
  should: { label: '应当', tone: 'should' },
  deferred: { label: '延后', tone: 'deferred' }
}
const REQ_STATUS: Record<string, { label: string; tone: BadgeTone }> = {
  ok: { label: '完整', tone: 'success' },
  pending: { label: '待补', tone: 'warning' },
  missing: { label: '缺失', tone: 'danger' },
  conflict: { label: '冲突', tone: 'danger' }
}
const TC_STATUS: Record<string, { label: string; tone: BadgeTone }> = {
  draft: { label: '草稿', tone: 'draft' },
  reviewed: { label: '已评审', tone: 'reviewing' },
  executed: { label: '已执行', tone: 'success' },
  blocked: { label: '阻塞', tone: 'blocked' }
}
const CHANNEL: Record<string, string> = {
  ui: 'UI',
  unit: '单元',
  req: '需求',
  file: '文件',
  manual: '人工',
  log: '日志',
  unknown: '未知',
  none: '无'
}
const EXEC_ORDER = ['自动化', '半自动', '混合', '手动']
const PRIORITY_ORDER = ['P0', 'P1', 'P2', 'P3']

export function specStatusLabel(status: string): string {
  return SPEC_STATUS[status]?.label ?? (status || '未知')
}
export function specStatusTone(status: string): BadgeTone {
  return SPEC_STATUS[status]?.tone ?? 'neutral'
}
export function gateStatusLabel(status: string): string {
  return GATE_STATUS[status]?.label ?? status
}
export function gateStatusTone(status: string): BadgeTone {
  return GATE_STATUS[status]?.tone ?? 'neutral'
}
export function tierLabel(tier: string): string {
  return TIER[tier]?.label ?? (tier || '未分档')
}
export function tierTone(tier: string): BadgeTone {
  return TIER[tier]?.tone ?? 'neutral'
}
export function reqStatusLabel(status: string): string {
  return REQ_STATUS[status]?.label ?? (status || '未知')
}
export function reqStatusTone(status: string): BadgeTone {
  return REQ_STATUS[status]?.tone ?? 'neutral'
}
export function tcStatusLabel(status: string): string {
  return TC_STATUS[status]?.label ?? (status || '未知')
}
export function tcStatusTone(status: string): BadgeTone {
  return TC_STATUS[status]?.tone ?? 'neutral'
}
export function execLabel(mode: string): string {
  return mode || '未标注'
}
export function execTone(mode: string): BadgeTone {
  if (mode === '自动化') return 'auto'
  if (mode === '半自动' || mode === '混合') return 'semi'
  if (mode === '手动') return 'manual'
  return 'neutral'
}
export function priorityTone(priority: string): BadgeTone {
  if (priority === 'P0') return 'p0'
  if (priority === 'P1') return 'p1'
  if (priority === 'P2') return 'p2'
  if (priority === 'P3') return 'p3'
  return 'neutral'
}
export function channelLabel(channelType: string): string {
  if (!channelType) return '未标注'
  return CHANNEL[channelType] ?? channelType
}
export function endpointLabel(endpointNorm: string, raw?: string): string {
  if (endpointNorm === 'both') return '双端'
  if (endpointNorm === 'android') return 'Android'
  if (endpointNorm === 'ios') return 'iOS'
  if (endpointNorm === 'req') return '需求'
  return raw || '未标注'
}

// ── 小工具 ──────────────────────────────────────────────────────────────────

function asString(v: unknown): string {
  if (typeof v === 'string') return v
  if (v == null) return ''
  if (typeof v === 'number' || typeof v === 'boolean') return String(v)
  return ''
}

function asStringArray(v: unknown): string[] {
  if (!Array.isArray(v)) return []
  const out: string[] = []
  for (const x of v) {
    if (typeof x === 'string') out.push(x)
    else if (typeof x === 'number' || typeof x === 'boolean') out.push(String(x))
  }
  return out
}

function asNumber(v: unknown): number {
  const n = Number(v)
  return Number.isFinite(n) ? n : 0
}

function truthy(v: unknown): boolean {
  if (v === true || v === 1) return true
  if (typeof v === 'string') {
    const s = v.trim().toLowerCase()
    return s === 'true' || s === '1' || s === 'yes'
  }
  return false
}

function oneLine(text: string): string {
  return text.replace(/\s+/g, ' ').trim()
}

function truncate(text: string, max: number): string {
  const t = oneLine(text)
  if (t.length <= max) return t
  return t.slice(0, Math.max(0, max - 1)) + '…'
}

function parseJson<T>(text: string | null | undefined, fallback: T): T {
  if (!text) return fallback
  try {
    const parsed = JSON.parse(text)
    return (parsed ?? fallback) as T
  } catch {
    return fallback
  }
}

function bump(map: Map<string, number>, key: string, by = 1): void {
  map.set(key, (map.get(key) ?? 0) + by)
}

function sortedStats(map: Map<string, number>, labelOf: (key: string) => string, toneOf?: (key: string) => BadgeTone, order?: string[]): StatusCount[] {
  const entries = [...map.entries()].filter(([, count]) => count > 0)
  entries.sort((a, b) => {
    if (order) {
      const ia = order.indexOf(a[0])
      const ib = order.indexOf(b[0])
      if (ia !== -1 || ib !== -1) return (ia === -1 ? 999 : ia) - (ib === -1 ? 999 : ib)
    }
    return b[1] - a[1] || a[0].localeCompare(b[0])
  })
  return entries.map(([key, count]) => ({
    key,
    label: labelOf(key),
    count,
    ...(toneOf ? { tone: toneOf(key) } : {})
  }))
}

function countBy<T>(items: T[], keyFn: (item: T) => string): DeviceStat[] {
  const map = new Map<string, number>()
  for (const item of items) bump(map, keyFn(item))
  return [...map.entries()]
    .map(([key, count]) => ({ key, count }))
    .sort((a, b) => b.count - a.count || a.key.localeCompare(b.key))
}

function statString(stats: DeviceStat[]): string {
  return stats
    .slice(0, 3)
    .map((s) => `${s.key} ${s.count}`)
    .join(' · ')
}

// ── Taxonomy 解析 ───────────────────────────────────────────────────────────

export interface ParsedTaxonomy {
  loaded: boolean
  groupsCount: number
  /** taxonomy `match`（整页归属）: specId -> submodule ids（按 taxonomy 顺序） */
  whole: Map<string, string[]>
  /** taxonomy `matchFr`: specId -> [{ subId, frIds }]（按 taxonomy 顺序） */
  byFr: Map<string, { subId: string; frIds: string[] }[]>
  groupName: Map<string, string>
  domainName: Map<string, string>
}

export function emptyTaxonomy(): ParsedTaxonomy {
  return {
    loaded: false,
    groupsCount: 0,
    whole: new Map(),
    byFr: new Map(),
    groupName: new Map(),
    domainName: new Map()
  }
}

/**
 * 解析 taxonomy.json（v19 结构：domains[].code + groups[].code / match / matchFr）。
 * 兼容旧版 id 字段。`matchFr` 为数组的异常配置（如 SANDBOX: ["SANDBOX"]）先忽略，
 * 后续由 requirementIds / spec.module 回退规则落到真实子模块，不编造归属。
 */
export function parseTaxonomy(text: string | null | undefined, submoduleIds: Set<string>): ParsedTaxonomy {
  if (!text) return emptyTaxonomy()
  let data: unknown
  try {
    data = JSON.parse(text)
  } catch {
    return emptyTaxonomy()
  }
  if (!data || typeof data !== 'object') return emptyTaxonomy()
  const root = data as Record<string, unknown>
  const domains = Array.isArray(root.domains) ? root.domains : []
  const tax = emptyTaxonomy()
  tax.loaded = true
  for (const d of domains) {
    if (!d || typeof d !== 'object') continue
    const dom = d as Record<string, unknown>
    const domCode = asString(dom.code) || asString(dom.id)
    if (!domCode) continue
    const domName = asString(dom.name) || domCode
    tax.domainName.set(`icc/${domCode}`, domName)
    const groups = Array.isArray(dom.groups) ? dom.groups : []
    for (const g of groups) {
      if (!g || typeof g !== 'object') continue
      const grp = g as Record<string, unknown>
      const grpCode = asString(grp.code) || asString(grp.id)
      if (!grpCode) continue
      const subId = `icc/${domCode}/${grpCode}`
      tax.groupsCount += 1
      tax.groupName.set(subId, asString(grp.name) || grpCode)
      if (!submoduleIds.has(subId)) continue
      const match = grp.match
      if (Array.isArray(match)) {
        for (const s of match) {
          if (typeof s !== 'string' || !s) continue
          const list = tax.whole.get(s) ?? []
          if (!list.includes(subId)) list.push(subId)
          tax.whole.set(s, list)
        }
      }
      const matchFr = grp.matchFr
      if (matchFr && typeof matchFr === 'object' && !Array.isArray(matchFr)) {
        for (const [specId, frIdsRaw] of Object.entries(matchFr as Record<string, unknown>)) {
          if (!specId) continue
          const frIds = Array.isArray(frIdsRaw) ? asStringArray(frIdsRaw) : []
          const list = tax.byFr.get(specId) ?? []
          if (!list.some((x) => x.subId === subId)) list.push({ subId, frIds })
          tax.byFr.set(specId, list)
        }
      }
    }
  }
  return tax
}

// ── 模型类型 ────────────────────────────────────────────────────────────────

export interface SpecPlacement {
  /** null 表示未映射（面板在「未映射」模块里展示） */
  subId: string | null
  /** taxonomy.match / taxonomy.matchFr / requirementIds / spec.module / unmapped */
  source: string
  alsoIn: { subId: string; label: string }[]
}

export interface AcModel {
  id: string
  fullId: string
  specId: string
  frId: string
  title: string
  tier: string
  channel: string
  channelType: string
  criteria: string
  precondition: string
  action: string
  expected: string
  note: string
  platform: string
  blocked: boolean
  brs: BrBrief[]
  tcCount: number
  tpCount: number
  moduleCode: string
}

export interface FrModel {
  id: string
  fullId: string
  specId: string
  title: string
  text: string
  tier: string
  channel: string
  acs: AcModel[]
  tcCount: number
  tpCount: number
  mustAc: number
  deferredAc: number
  coveredAcs: number
  moduleCode: string
}

export interface RiskModel {
  id: string
  desc: string
  level?: string
  blast?: string
}

export interface OpenQuestionModel {
  id: string
  question: string
  owner?: string
}

export interface SpecModel {
  specId: string
  title: string
  summary: string
  module: string
  domain: string
  version: string
  revisionLabel?: string
  status: string
  gateStatus?: string
  tags: string[]
  risks: RiskModel[]
  openQuestions: OpenQuestionModel[]
  requirementIds: string[]
  frs: FrModel[]
  orphanAcs: AcModel[]
  brs: BrBrief[]
  placement: SpecPlacement
  counts: {
    frs: number
    acs: number
    must: number
    deferred: number
    should: number
    cases: number
    testpoints: number
    brs: number
    risks: number
    openQuestions: number
  }
  tcCount: number
  tpCount: number
  acCount: number
  coveredAcs: number
  moduleCode: string
}

export interface ReqModel {
  reqId: string
  title: string
  statement: string
  acceptance: string
  status: string
  moduleCode: string
  subId: string | null
  functionDomain: string
  functionGroup: string
  moduleName: string
  issues: string[]
  interactionCount: number
  linkedCaseIds: string[]
  tcCount: number
  tpCount: number
}

export interface SubmoduleModel {
  id: string
  code: string
  name: string
  moduleId: string
  moduleName: string
  sort: number
  domainName: string
  specs: SpecModel[]
  reqs: ReqModel[]
}

export interface ModuleModel {
  id: string
  code: string
  name: string
  sort: number
  submodules: SubmoduleModel[]
}

export class ModelError extends Error {
  readonly code: string
  readonly errorInfo: ErrorInfo
  constructor(code: string, message: string) {
    super(message)
    this.name = 'ModelError'
    this.code = code
    this.errorInfo = { code, message }
  }
}

interface SearchEntry {
  nodeId: string
  kind: NodeKind
  code: string
  label: string
  body: string
  path: PathItem[]
  kindBias: number
  lc: string
  ll: string
  lb: string
  lhay: string
}

const KIND_ORDER: Record<string, number> = { spec: 0, ac: 1, fr: 2, req: 3, tc: 4 }
const KIND_BIAS: Record<string, number> = { spec: 20, ac: 12, fr: 10, req: 8, tc: 4 }

function parseSpecObject(raw: Record<string, unknown>): {
  spec: Omit<SpecModel, 'placement' | 'moduleCode'>
  frs: Omit<FrModel, 'moduleCode'>[]
  orphanAcs: AcModel[]
} | null {
  const specId = asString(raw.specId) || asString(raw.id)
  if (!specId) return null
  const rawBrs = Array.isArray(raw.brs) ? raw.brs : []
  const brs: BrBrief[] = []
  const brsByFr = new Map<string, BrBrief[]>()
  for (const b of rawBrs) {
    if (!b || typeof b !== 'object') continue
    const rb = b as Record<string, unknown>
    const brief: BrBrief = {
      id: asString(rb.id),
      title: asString(rb.title),
      rule: asString(rb.rule) || asString(rb.text),
      brType: asString(rb.brType) || undefined,
      appliesTo: asString(rb.appliesTo) || undefined
    }
    brs.push(brief)
    if (brief.appliesTo) {
      const targets = brief.appliesTo.split(/[,\s/]+/).filter(Boolean)
      for (const t of targets) {
        const list = brsByFr.get(t) ?? []
        list.push(brief)
        brsByFr.set(t, list)
      }
    }
  }
  const rawFrs = Array.isArray(raw.frs) ? raw.frs : []
  const frs: Omit<FrModel, 'moduleCode'>[] = []
  for (const f of rawFrs) {
    if (!f || typeof f !== 'object') continue
    const rf = f as Record<string, unknown>
    const frId = asString(rf.id)
    if (!frId) continue
    const rawAcs = Array.isArray(rf.acs) ? rf.acs : []
    const acs: AcModel[] = []
    for (const a of rawAcs) {
      if (!a || typeof a !== 'object') continue
      const ra = a as Record<string, unknown>
      const acId = asString(ra.id)
      if (!acId) continue
      acs.push({
        id: acId,
        fullId: `${specId}/${acId}`,
        specId,
        frId,
        title: asString(ra.title),
        tier: asString(ra.tier).toLowerCase(),
        channel: asString(ra.channel),
        channelType: asString(ra.channelType),
        criteria: asString(ra.criteria),
        precondition: asString(ra.precondition),
        action: asString(ra.action),
        expected: asString(ra.expected),
        note: asString(ra['可构造性']) || asString(ra.note),
        platform: asString(ra.platform),
        blocked: truthy(ra.blocked),
        brs: brsByFr.get(frId) ?? [],
        tcCount: 0,
        tpCount: 0,
        moduleCode: ''
      })
    }
    frs.push({
      id: frId,
      fullId: `${specId}#${frId}`,
      specId,
      title: asString(rf.title),
      text: asString(rf.text),
      tier: asString(rf.tier),
      channel: asString(rf.channel),
      acs,
      tcCount: 0,
      tpCount: 0,
      mustAc: 0,
      deferredAc: 0,
      coveredAcs: 0
    })
  }
  const orphanAcs: AcModel[] = []
  const rawOrphans = Array.isArray(raw.orphanAcs) ? raw.orphanAcs : []
  for (const a of rawOrphans) {
    if (!a || typeof a !== 'object') continue
    const ra = a as Record<string, unknown>
    const acId = asString(ra.id)
    if (!acId) continue
    orphanAcs.push({
      id: acId,
      fullId: `${specId}/${acId}`,
      specId,
      frId: '',
      title: asString(ra.title),
      tier: asString(ra.tier).toLowerCase(),
      channel: asString(ra.channel),
      channelType: asString(ra.channelType),
      criteria: asString(ra.criteria),
      precondition: asString(ra.precondition),
      action: asString(ra.action),
      expected: asString(ra.expected),
      note: asString(ra['可构造性']) || asString(ra.note),
      platform: asString(ra.platform),
      blocked: truthy(ra.blocked),
      brs: [],
      tcCount: 0,
      tpCount: 0,
      moduleCode: ''
    })
  }
  const risks: RiskModel[] = (Array.isArray(raw.risks) ? raw.risks : [])
    .filter((r): r is Record<string, unknown> => Boolean(r) && typeof r === 'object')
    .map((r) => ({
      id: asString(r.id),
      desc: asString(r.desc),
      ...(asString(r.level) ? { level: asString(r.level) } : {}),
      ...(asString(r.blast) ? { blast: asString(r.blast) } : {})
    }))
  const openQuestions: OpenQuestionModel[] = (Array.isArray(raw.openQuestions) ? raw.openQuestions : [])
    .filter((q): q is Record<string, unknown> => Boolean(q) && typeof q === 'object')
    .map((q) => ({
      id: asString(q.id),
      question: asString(q.question),
      ...(asString(q.owner) ? { owner: asString(q.owner) } : {})
    }))
  const gateRaw = raw.gateStatus ?? (raw.gate && typeof raw.gate === 'object' ? (raw.gate as Record<string, unknown>).status : undefined)
  const gateStatus = gateRaw == null || gateRaw === '' ? undefined : asString(gateRaw)
  const revisionLabel = asString(raw.revisionLabel)
  const spec: Omit<SpecModel, 'placement' | 'moduleCode'> = {
    specId,
    title: asString(raw.title) || specId,
    summary: asString(raw.summary),
    module: asString(raw.module),
    domain: asString(raw.domain),
    version: asString(raw.version),
    ...(revisionLabel ? { revisionLabel } : {}),
    status: asString(raw.status),
    ...(gateStatus ? { gateStatus } : {}),
    tags: asStringArray(raw.tags),
    risks,
    openQuestions,
    requirementIds: asStringArray(raw.requirementIds),
    frs: [],
    orphanAcs,
    brs,
    counts: { frs: 0, acs: 0, must: 0, deferred: 0, should: 0, cases: 0, testpoints: 0, brs: brs.length, risks: risks.length, openQuestions: openQuestions.length },
    tcCount: 0,
    tpCount: 0,
    acCount: 0,
    coveredAcs: 0
  }
  return { spec, frs, orphanAcs }
}

export class ReqModelIndex {
  readonly modules: ModuleModel[] = []
  readonly moduleById = new Map<string, ModuleModel>()
  readonly submoduleById = new Map<string, SubmoduleModel>()
  readonly specById = new Map<string, SpecModel>()
  readonly frById = new Map<string, FrModel>()
  readonly acById = new Map<string, AcModel>()
  readonly reqById = new Map<string, ReqModel>()
  readonly reqBySub = new Map<string, ReqModel[]>()
  readonly specs: SpecModel[] = []
  readonly allAcs: AcModel[] = []
  readonly unmappedSpecs: SpecModel[] = []
  readonly unmappedReqs: ReqModel[] = []
  readonly orphanParents: string[] = []
  readonly raw: RawStoreData
  readonly taxonomy: ParsedTaxonomy
  readonly rootName: string
  private searchEntries: SearchEntry[] | null = null
  private readonly rootPathItem: PathItem
  private readonly unmappedPathItem: PathItem

  constructor(raw: RawStoreData, taxonomy: ParsedTaxonomy) {
    this.raw = raw
    this.taxonomy = taxonomy
    const hierarchy = raw.hierarchy
    const system = hierarchy.find((h) => h.level === 'system')
    this.rootName = system?.name || '需求用例'
    this.rootPathItem = { id: 'root', label: this.rootName, kind: 'root' }
    this.unmappedPathItem = { id: 'unmapped', label: '未映射', kind: 'module' }

    // 1) 层级
    const moduleRows = hierarchy.filter((h) => h.level === 'module').sort((a, b) => a.sort - b.sort || a.id.localeCompare(b.id))
    const subRows = hierarchy.filter((h) => h.level === 'submodule').sort((a, b) => a.sort - b.sort || a.id.localeCompare(b.id))
    for (const row of moduleRows) {
      const module: ModuleModel = {
        id: row.id,
        code: row.id.split('/').pop() || row.id,
        name: row.name || row.id,
        sort: Number(row.sort) || 0,
        submodules: []
      }
      this.modules.push(module)
      this.moduleById.set(module.id, module)
    }
    for (const row of subRows) {
      const moduleId = row.parent_id || row.id.split('/').slice(0, 2).join('/')
      const module = this.moduleById.get(moduleId)
      if (!module) continue
      const sub: SubmoduleModel = {
        id: row.id,
        code: row.id.split('/').pop() || row.id,
        name: row.name || row.id,
        moduleId: module.id,
        moduleName: module.name,
        sort: Number(row.sort) || 0,
        domainName: taxonomy.domainName.get(module.id) || module.name,
        specs: [],
        reqs: []
      }
      module.submodules.push(sub)
      this.submoduleById.set(sub.id, sub)
    }
    const subIds = new Set(this.submoduleById.keys())

    // 2) REQ（按 functionDomain/functionGroup 落到子模块）
    const reqRows = [...raw.reqs].sort((a, b) => a.key.localeCompare(b.key))
    for (const row of reqRows) {
      const data = parseJson<Record<string, unknown>>(row.data, {})
      const reqId = asString(data.id) || row.key
      if (!reqId) continue
      const functionDomain = asString(data.functionDomain)
      const functionGroup = asString(data.functionGroup)
      const candidateSub = functionDomain && functionGroup ? `icc/${functionDomain}/${functionGroup}` : ''
      const subId = subIds.has(candidateSub) ? candidateSub : null
      const sub = subId ? this.submoduleById.get(subId) : undefined
      const links = Array.isArray(data.links) ? data.links : []
      const linkedCaseIds: string[] = []
      for (const l of links) {
        if (l && typeof l === 'object') {
          const id = asString((l as Record<string, unknown>).testcaseId)
          if (id && !linkedCaseIds.includes(id)) linkedCaseIds.push(id)
        }
      }
      const interactions = Array.isArray(data.interactions) ? data.interactions : []
      const req: ReqModel = {
        reqId,
        title: asString(data.title) || reqId,
        statement: asString(data.statement),
        acceptance: asString(data.acceptance),
        status: asString(data.status),
        moduleCode: sub ? sub.moduleId : 'unmapped',
        subId,
        functionDomain,
        functionGroup,
        moduleName: asString(data.moduleName),
        issues: asStringArray(data.issues),
        interactionCount: asNumber(data.interactionCount) || interactions.length,
        linkedCaseIds,
        tcCount: raw.tcCountByParent.get(reqId) ?? 0,
        tpCount: raw.tpCountByAc.get(reqId) ?? 0
      }
      this.reqById.set(reqId, req)
      if (sub) {
        sub.reqs.push(req)
        const list = this.reqBySub.get(sub.id) ?? []
        list.push(req)
        this.reqBySub.set(sub.id, list)
      } else {
        this.unmappedReqs.push(req)
      }
    }

    // 3) SPEC + FR + AC
    const tcCountByParent = raw.tcCountByParent
    const tpCountByAc = raw.tpCountByAc
    const specRows = [...raw.specs].sort((a, b) => a.key.localeCompare(b.key))
    const pending: { spec: Omit<SpecModel, 'placement' | 'moduleCode'>; frs: Omit<FrModel, 'moduleCode'>[]; orphanAcs: AcModel[] }[] = []
    for (const row of specRows) {
      const data = parseJson<Record<string, unknown> | null>(row.data, null)
      if (!data || typeof data !== 'object') continue
      const parsed = parseSpecObject(data)
      if (parsed) pending.push(parsed)
    }

    const choosePlacement = (spec: Omit<SpecModel, 'placement' | 'moduleCode'>, frs: Omit<FrModel, 'moduleCode'>[]): SpecPlacement => {
      const also: { subId: string; label: string }[] = []
      const pushAlso = (subId: string) => {
        if (!subId || subId === primary) return
        if (also.some((x) => x.subId === subId)) return
        also.push({ subId, label: this.submoduleById.get(subId)?.name || this.taxonomy.groupName.get(subId) || subId })
      }
      let primary: string | null = null
      let source = 'unmapped'
      const whole = (taxonomy.whole.get(spec.specId) ?? []).filter((s) => subIds.has(s))
      const byFr = (taxonomy.byFr.get(spec.specId) ?? []).filter((x) => subIds.has(x.subId))
      if (whole.length > 0) {
        primary = whole[0]
        source = 'taxonomy.match'
      } else if (byFr.length > 0) {
        const frIds = new Set(frs.map((f) => f.id))
        let best: { subId: string; present: number; listed: number; order: number } | null = null
        byFr.forEach((cand, idx) => {
          const present = cand.frIds.filter((id) => frIds.has(id)).length
          const better =
            !best ||
            present > best.present ||
            (present === best.present && cand.frIds.length > best.listed) ||
            (present === best.present && cand.frIds.length === best.listed && idx < best.order)
          if (better) best = { subId: cand.subId, present, listed: cand.frIds.length, order: idx }
        })
        if (best) {
          primary = (best as { subId: string }).subId
          source = 'taxonomy.matchFr'
        }
      }
      if (!primary) {
        const counts = new Map<string, number>()
        for (const rid of spec.requirementIds) {
          const req = this.reqById.get(rid)
          if (req?.subId) bump(counts, req.subId)
        }
        if (counts.size > 0) {
          const ordered = [...counts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
          primary = ordered[0][0]
          source = 'requirementIds'
        }
      }
      if (!primary && spec.module) {
        const matches = [...subIds].filter((id) => id.split('/').pop() === spec.module)
        if (matches.length === 1) {
          primary = matches[0]
          source = 'spec.module'
        }
      }
      for (const s of whole) pushAlso(s)
      for (const c of byFr) pushAlso(c.subId)
      return { subId: primary, source, alsoIn: also }
    }

    for (const item of pending) {
      const placement = choosePlacement(item.spec, item.frs)
      const sub = placement.subId ? this.submoduleById.get(placement.subId) : undefined
      const moduleCode = sub ? sub.moduleId : 'unmapped'
      const spec: SpecModel = {
        ...item.spec,
        placement,
        moduleCode,
        frs: [],
        orphanAcs: item.orphanAcs
      }
      let must = 0
      let deferred = 0
      let should = 0
      let acCount = 0
      let cases = 0
      let tps = 0
      let covered = 0
      const tallyAc = (ac: AcModel) => {
        ac.tcCount = tcCountByParent.get(ac.fullId) ?? 0
        ac.tpCount = tpCountByAc.get(ac.fullId) ?? 0
        ac.moduleCode = moduleCode
        acCount += 1
        cases += ac.tcCount
        tps += ac.tpCount
        if (ac.tier === 'must') must += 1
        else if (ac.tier === 'deferred') deferred += 1
        else if (ac.tier === 'should') should += 1
        if (ac.tcCount > 0 || ac.tpCount > 0) covered += 1
        if (!this.acById.has(ac.fullId)) {
          this.acById.set(ac.fullId, ac)
          this.allAcs.push(ac)
        }
      }
      for (const frDraft of item.frs) {
        const fr: FrModel = { ...frDraft, moduleCode, acs: frDraft.acs }
        let frMust = 0
        let frDeferred = 0
        let frCovered = 0
        let frCases = 0
        let frTps = 0
        for (const ac of fr.acs) {
          const before = acCount
          tallyAc(ac)
          if (acCount > before) {
            if (ac.tier === 'must') frMust += 1
            else if (ac.tier === 'deferred') frDeferred += 1
            if (ac.tcCount > 0 || ac.tpCount > 0) frCovered += 1
          }
          frCases += ac.tcCount
          frTps += ac.tpCount
        }
        fr.tcCount = frCases
        fr.tpCount = frTps
        fr.mustAc = frMust
        fr.deferredAc = frDeferred
        fr.coveredAcs = frCovered
        spec.frs.push(fr)
        this.frById.set(fr.fullId, fr)
      }
      for (const ac of spec.orphanAcs) tallyAc(ac)
      spec.counts = {
        frs: spec.frs.length,
        acs: acCount,
        must,
        deferred,
        should,
        cases,
        testpoints: tps,
        brs: spec.brs.length,
        risks: spec.risks.length,
        openQuestions: spec.openQuestions.length
      }
      spec.tcCount = cases
      spec.tpCount = tps
      spec.acCount = acCount
      spec.coveredAcs = covered
      this.specs.push(spec)
      this.specById.set(spec.specId, spec)
      if (sub) sub.specs.push(spec)
      else this.unmappedSpecs.push(spec)
    }

    // 4) 校验形如「用例 parent / 测试点 ac_id」里是否有完全失联的 parent（不静默丢数据）
    for (const parentId of tcCountByParent.keys()) {
      if (!this.acById.has(parentId) && !this.reqById.has(parentId)) {
        this.orphanParents.push(parentId)
      }
    }
    this.orphanParents.sort()
  }

  // ── 路径工具 ──────────────────────────────────────────────────────────────

  rootItem(): PathItem {
    return this.rootPathItem
  }
  moduleItem(module: ModuleModel): PathItem {
    return { id: module.id, label: module.name, kind: 'module' }
  }
  subItem(sub: SubmoduleModel): PathItem {
    return { id: sub.id, label: sub.name, kind: 'submodule' }
  }
  specItem(spec: SpecModel): PathItem {
    return { id: spec.specId, label: spec.specId, kind: 'spec' }
  }
  frItem(fr: FrModel): PathItem {
    return { id: fr.fullId, label: fr.id, kind: 'fr' }
  }
  acItem(ac: AcModel): PathItem {
    return { id: ac.fullId, label: ac.id, kind: 'ac' }
  }
  reqGroupItem(subId: string): PathItem {
    return { id: `reqgroup:${subId}`, label: subId === 'unmapped' ? '未映射需求' : '关联需求', kind: 'reqgroup' }
  }
  reqItem(req: ReqModel): PathItem {
    return { id: req.reqId, label: req.reqId, kind: 'req' }
  }
  tpGroupItem(parentId: string): PathItem {
    return { id: `tpgroup:${parentId}`, label: '测试点', kind: 'tpgroup' }
  }
  tcItem(caseId: string): PathItem {
    return { id: `tc:${caseId}`, label: caseId, kind: 'tc' }
  }
  tpItem(tpId: string): PathItem {
    return { id: `tp:${tpId}`, label: tpId, kind: 'tp' }
  }

  ancestorsForModule(module: ModuleModel): PathItem[] {
    return [this.moduleItem(module)]
  }
  ancestorsForSub(sub: SubmoduleModel): PathItem[] {
    const module = this.moduleById.get(sub.moduleId)
    return module ? [this.rootPathItem, this.moduleItem(module)] : [this.rootPathItem]
  }
  ancestorsForSpec(spec: SpecModel): PathItem[] {
    const subId = spec.placement.subId
    if (!subId) return [this.rootPathItem, this.unmappedPathItem]
    const sub = this.submoduleById.get(subId)
    if (!sub) return [this.rootPathItem, this.unmappedPathItem]
    const module = this.moduleById.get(sub.moduleId)
    if (!module) return [this.rootPathItem, this.unmappedPathItem]
    return [this.rootPathItem, this.moduleItem(module), this.subItem(sub)]
  }
  specPathWithSelf(spec: SpecModel): PathItem[] {
    return [...this.ancestorsForSpec(spec), this.specItem(spec)]
  }
  ancestorsForFr(fr: FrModel): PathItem[] {
    const spec = this.specById.get(fr.specId)
    if (!spec) return [this.rootPathItem]
    return [...this.ancestorsForSpec(spec), this.specItem(spec)]
  }
  ancestorsForAc(ac: AcModel): PathItem[] {
    const spec = this.specById.get(ac.specId)
    if (!spec) return [this.rootPathItem]
    const base = [...this.ancestorsForSpec(spec), this.specItem(spec)]
    const fr = this.frById.get(`${spec.specId}#${ac.frId}`)
    return fr ? [...base, this.frItem(fr)] : base
  }
  ancestorsForReq(req: ReqModel): PathItem[] {
    if (!req.subId) return [this.rootPathItem, this.unmappedPathItem, this.reqGroupItem('unmapped')]
    const sub = this.submoduleById.get(req.subId)
    if (!sub) return [this.rootPathItem, this.unmappedPathItem, this.reqGroupItem('unmapped')]
    return [...this.ancestorsForSub(sub), this.subItem(sub), this.reqGroupItem(sub.id)]
  }
  ancestorsForReqGroup(subId: string): PathItem[] {
    if (subId === 'unmapped') return [this.rootPathItem, this.unmappedPathItem]
    const sub = this.submoduleById.get(subId)
    if (!sub) throw new ModelError('not_found', `未找到需求分组：${subId}`)
    return [...this.ancestorsForSub(sub), this.subItem(sub)]
  }
  /** 父节点（AC 或 REQ 或未挂载 parent）从根到自身的完整路径（用于 TC/TP 的祖先路径） */
  parentPathWithSelf(parentId: string): PathItem[] {
    const ac = this.acById.get(parentId)
    if (ac) return [...this.ancestorsForAc(ac), this.acItem(ac)]
    const req = this.reqById.get(parentId)
    if (req) return [...this.ancestorsForReq(req), this.reqItem(req)]
    return this.orphanParents.includes(parentId) ? [this.rootPathItem, this.unmappedPathItem] : [this.rootPathItem]
  }

  // ── 摘要 / 统计 ───────────────────────────────────────────────────────────

  private specStats(spec: SpecModel): StatsSnapshot {
    return {
      specs: 1,
      frs: spec.counts.frs,
      acs: spec.counts.acs,
      reqs: 0,
      cases: spec.tcCount,
      testpoints: spec.tpCount,
      brs: spec.counts.brs,
      mustAc: spec.counts.must,
      deferredAc: spec.counts.deferred,
      mustCovered: this.countMustCovered(spec)
    }
  }

  private countMustCovered(spec: SpecModel): number {
    let n = 0
    for (const fr of spec.frs) for (const ac of fr.acs) if (ac.tier === 'must' && (ac.tcCount > 0 || ac.tpCount > 0)) n += 1
    for (const ac of spec.orphanAcs) if (ac.tier === 'must' && (ac.tcCount > 0 || ac.tpCount > 0)) n += 1
    return n
  }

  private snapshotOf(specs: SpecModel[], reqs: ReqModel[]): StatsSnapshot {
    const s: StatsSnapshot = { specs: 0, frs: 0, acs: 0, reqs: 0, cases: 0, testpoints: 0, brs: 0, mustAc: 0, deferredAc: 0, mustCovered: 0 }
    for (const spec of specs) {
      s.specs += 1
      s.frs += spec.counts.frs
      s.acs += spec.counts.acs
      s.cases += spec.tcCount
      s.testpoints += spec.tpCount
      s.brs += spec.counts.brs
      s.mustAc += spec.counts.must
      s.deferredAc += spec.counts.deferred
      s.mustCovered += this.countMustCovered(spec)
    }
    for (const req of reqs) {
      s.reqs += 1
      s.cases += req.tcCount
      s.testpoints += req.tpCount
    }
    return s
  }

  subStats(sub: SubmoduleModel): StatsSnapshot {
    return this.snapshotOf(sub.specs, sub.reqs)
  }
  moduleStats(module: ModuleModel): StatsSnapshot {
    const specs: SpecModel[] = []
    const reqs: ReqModel[] = []
    for (const sub of module.submodules) {
      specs.push(...sub.specs)
      reqs.push(...sub.reqs)
    }
    return this.snapshotOf(specs, reqs)
  }
  unmappedStats(): StatsSnapshot {
    return this.snapshotOf(this.unmappedSpecs, this.unmappedReqs)
  }
  globalSnapshot(): StatsSnapshot {
    const specs = this.specs
    const reqs = [...this.reqById.values()]
    return this.snapshotOf(specs, reqs)
  }
  get hasUnmapped(): boolean {
    return this.unmappedSpecs.length > 0 || this.unmappedReqs.length > 0 || this.orphanParents.length > 0
  }

  private dotFor(cases: number, testpoints: number, applicable: boolean): DotTone {
    if (!applicable) return 'none'
    if (cases > 0) return 'ok'
    if (testpoints > 0) return 'partial'
    return 'bad'
  }

  rootSummary(): NodeSummary {
    const snap = this.globalSnapshot()
    const childCount = this.modules.length + (this.hasUnmapped ? 1 : 0)
    return {
      id: 'root',
      kind: 'root',
      code: 'ROOT',
      label: this.rootName,
      sub: `${snap.specs} 需求页 · ${snap.frs} FR · ${snap.acs} AC · ${snap.reqs} REQ · ${snap.cases} 用例`,
      badges: [
        { text: `SPEC ${snap.specs}`, tone: 'accent' },
        { text: `AC ${snap.acs}`, tone: 'info' },
        { text: `用例 ${snap.cases}`, tone: 'neutral' },
        { text: `测试点 ${snap.testpoints}`, tone: 'violet' }
      ],
      hasChildren: childCount > 0,
      childCount,
      tcCount: snap.cases,
      tpCount: snap.testpoints,
      dot: 'none',
      moduleCode: 'root'
    }
  }

  moduleSummary(module: ModuleModel): NodeSummary {
    const snap = this.moduleStats(module)
    return {
      id: module.id,
      kind: 'module',
      code: module.code,
      label: module.name,
      sub: `${module.submodules.length} 子模块 · ${snap.specs} SPEC · ${snap.reqs} REQ`,
      badges: [
        { text: `SPEC ${snap.specs}`, tone: 'accent' },
        { text: `AC ${snap.acs}`, tone: 'info' },
        { text: `用例 ${snap.cases}`, tone: snap.cases > 0 ? 'success' : 'neutral' }
      ],
      hasChildren: module.submodules.length > 0,
      childCount: module.submodules.length,
      tcCount: snap.cases,
      tpCount: snap.testpoints,
      dot: 'none',
      moduleCode: module.id
    }
  }

  unmappedModuleSummary(): NodeSummary {
    const snap = this.unmappedStats()
    const specCount = this.unmappedSpecs.length
    const reqCount = this.unmappedReqs.length
    const childCount = specCount + (reqCount + this.orphanParents.length > 0 ? 1 : 0)
    return {
      id: 'unmapped',
      kind: 'module',
      code: 'UNMAPPED',
      label: '未映射',
      sub: `${specCount} SPEC · ${reqCount} REQ`,
      badges: [
        { text: `SPEC ${specCount}`, tone: 'warning' },
        { text: `用例 ${snap.cases}`, tone: snap.cases > 0 ? 'success' : 'neutral' }
      ],
      hasChildren: childCount > 0,
      childCount,
      tcCount: snap.cases,
      tpCount: snap.testpoints,
      dot: 'none',
      moduleCode: 'unmapped'
    }
  }

  submoduleSummary(sub: SubmoduleModel): NodeSummary {
    const snap = this.subStats(sub)
    const childCount = sub.specs.length + (sub.reqs.length > 0 ? 1 : 0)
    return {
      id: sub.id,
      kind: 'submodule',
      code: sub.code,
      label: sub.name,
      sub: sub.domainName,
      badges: [
        { text: `SPEC ${sub.specs.length}`, tone: 'accent' },
        ...(sub.reqs.length > 0 ? [{ text: `REQ ${sub.reqs.length}`, tone: 'violet' as BadgeTone }] : []),
        { text: `用例 ${snap.cases}`, tone: snap.cases > 0 ? 'success' : 'neutral' }
      ],
      hasChildren: childCount > 0,
      childCount,
      tcCount: snap.cases,
      tpCount: snap.testpoints,
      dot: this.dotFor(snap.cases, snap.testpoints, childCount > 0),
      moduleCode: sub.moduleId
    }
  }

  specSummary(spec: SpecModel): NodeSummary {
    const badges: Badge[] = []
    if (spec.status) badges.push({ text: specStatusLabel(spec.status), tone: specStatusTone(spec.status), title: '需求页状态' })
    if (spec.gateStatus) badges.push({ text: gateStatusLabel(spec.gateStatus), tone: gateStatusTone(spec.gateStatus), title: '门禁状态' })
    badges.push({ text: `FR ${spec.counts.frs}`, tone: 'neutral', title: '功能需求数' })
    badges.push({ text: `AC ${spec.counts.acs}`, tone: 'info', title: `必须 ${spec.counts.must} · 应当 ${spec.counts.should} · 延后 ${spec.counts.deferred}` })
    badges.push({ text: `用例 ${spec.tcCount}`, tone: spec.tcCount > 0 ? 'success' : 'danger', title: '子树下关联用例数' })
    const childCount = spec.frs.length + spec.orphanAcs.length
    return {
      id: spec.specId,
      kind: 'spec',
      code: spec.specId,
      label: spec.title,
      sub: spec.summary || `${spec.module || spec.domain} · ${spec.version || '未标版本'}`,
      badges,
      hasChildren: childCount > 0,
      childCount,
      tcCount: spec.tcCount,
      tpCount: spec.tpCount,
      dot: this.dotFor(spec.coveredAcs, spec.tpCount, spec.acCount > 0),
      moduleCode: spec.moduleCode
    }
  }

  frSummary(fr: FrModel): NodeSummary {
    const badges: Badge[] = [{ text: `AC ${fr.acs.length}`, tone: 'info' }]
    if (fr.tier) badges.push({ text: tierLabel(fr.tier), tone: tierTone(fr.tier) })
    badges.push({ text: `用例 ${fr.tcCount}`, tone: fr.tcCount > 0 ? 'success' : fr.acs.length > 0 ? 'danger' : 'neutral' })
    return {
      id: fr.fullId,
      kind: 'fr',
      code: fr.id,
      label: fr.title || truncate(fr.text, 120) || fr.id,
      sub: fr.title && fr.text ? truncate(fr.text, 100) : undefined,
      badges,
      hasChildren: fr.acs.length > 0,
      childCount: fr.acs.length,
      tcCount: fr.tcCount,
      tpCount: fr.tpCount,
      dot: this.dotFor(fr.coveredAcs, fr.tpCount, fr.acs.length > 0),
      moduleCode: fr.moduleCode
    }
  }

  acSummary(ac: AcModel): NodeSummary {
    const label = oneLine(ac.criteria) || oneLine(ac.title) || oneLine(ac.expected) || '（未填写验收标准）'
    const badges: Badge[] = [{ text: tierLabel(ac.tier), tone: tierTone(ac.tier), title: 'tier' }]
    if (ac.channelType) badges.push({ text: channelLabel(ac.channelType), tone: 'neutral', title: '验收通道' })
    if (ac.tcCount > 0) badges.push({ text: `用例 ${ac.tcCount}`, tone: 'success', title: '关联用例数' })
    else badges.push({ text: ac.tpCount > 0 ? `仅测试点 ${ac.tpCount}` : '未覆盖', tone: ac.tpCount > 0 ? 'warning' : 'danger' })
    if (ac.blocked) badges.push({ text: '阻塞', tone: 'blocked' })
    return {
      id: ac.fullId,
      kind: 'ac',
      code: ac.id,
      label,
      sub: ac.tpCount > 0 ? `测试点 ${ac.tpCount} 条` : undefined,
      badges,
      hasChildren: ac.tcCount > 0 || ac.tpCount > 0,
      childCount: ac.tcCount + (ac.tpCount > 0 ? 1 : 0),
      tcCount: ac.tcCount,
      tpCount: ac.tpCount,
      dot: ac.tcCount > 0 ? 'ok' : ac.tpCount > 0 ? 'partial' : 'bad',
      moduleCode: ac.moduleCode
    }
  }

  reqGroupSummary(subId: string): NodeSummary {
    const reqs = this.reqBySub.get(subId) ?? []
    const snap = this.snapshotOf([], reqs)
    const sub = this.submoduleById.get(subId)
    return {
      id: `reqgroup:${subId}`,
      kind: 'reqgroup',
      code: 'REQ',
      label: '关联需求（REQ）',
      sub: `${reqs.length} 条独立需求 · ${snap.cases} 条挂载用例`,
      badges: [
        { text: `REQ ${reqs.length}`, tone: 'violet' },
        { text: `用例 ${snap.cases}`, tone: snap.cases > 0 ? 'success' : 'neutral' }
      ],
      hasChildren: reqs.length > 0,
      childCount: reqs.length,
      tcCount: snap.cases,
      tpCount: snap.testpoints,
      dot: this.dotFor(snap.cases, snap.testpoints, reqs.length > 0),
      moduleCode: sub ? sub.moduleId : 'unmapped'
    }
  }

  reqSummary(req: ReqModel): NodeSummary {
    const badges: Badge[] = [
      { text: reqStatusLabel(req.status), tone: reqStatusTone(req.status), title: '需求状态' },
      { text: `用例 ${req.tcCount}`, tone: req.tcCount > 0 ? 'success' : 'neutral' }
    ]
    if (req.tpCount > 0) badges.push({ text: `测试点 ${req.tpCount}`, tone: 'info' })
    const childCount = req.tcCount + (req.tpCount > 0 ? 1 : 0)
    return {
      id: req.reqId,
      kind: 'req',
      code: req.reqId,
      label: req.title || req.reqId,
      sub: req.statement ? truncate(req.statement, 110) : undefined,
      badges,
      hasChildren: childCount > 0,
      childCount,
      tcCount: req.tcCount,
      tpCount: req.tpCount,
      dot: this.dotFor(req.tcCount, req.tpCount, childCount > 0),
      moduleCode: req.moduleCode
    }
  }

  tcSummaryFromRow(row: RawTcSummaryRow): NodeSummary {
    const parent = this.parentOfTestParent(row.parent_tree_id)
    return {
      id: `tc:${row.case_id}`,
      kind: 'tc',
      code: row.case_id,
      label: row.title || row.case_id,
      sub: row.test_point ? truncate(row.test_point, 100) : undefined,
      badges: [
        { text: row.priority || '-', tone: priorityTone(row.priority), title: '优先级' },
        { text: execLabel(row.execution_mode), tone: execTone(row.execution_mode), title: '执行方式' },
        { text: tcStatusLabel(row.status), tone: tcStatusTone(row.status), title: '状态' }
      ],
      hasChildren: false,
      childCount: 0,
      tcCount: 1,
      tpCount: 0,
      dot: 'none',
      moduleCode: parent?.moduleCode ?? 'root'
    }
  }

  private parentOfTestParent(parentId: string): { moduleCode: string } | undefined {
    const ac = this.acById.get(parentId)
    if (ac) return { moduleCode: ac.moduleCode }
    const req = this.reqById.get(parentId)
    if (req) return { moduleCode: req.moduleCode }
    return undefined
  }

  tpGroupSummary(parentId: string): NodeSummary {
    const count = this.raw.tpCountByAc.get(parentId) ?? 0
    return {
      id: `tpgroup:${parentId}`,
      kind: 'tpgroup',
      code: 'TP',
      label: `测试点 ${count}`,
      sub: '展开查看触发条件、预期与来源',
      badges: [{ text: `${count} 条`, tone: 'info' }],
      hasChildren: count > 0,
      childCount: count,
      tcCount: 0,
      tpCount: count,
      dot: 'none',
      moduleCode: this.parentOfTestParent(parentId)?.moduleCode ?? 'root'
    }
  }

  tpSummary(row: RawTpRow): NodeSummary {
    const label = truncate(row.trigger || row.expected || row.tp_id, 150) || row.tp_id
    const badges: Badge[] = [
      { text: endpointLabel(row.endpoint_norm, row.endpoint), tone: 'neutral', title: '端' },
      { text: row.tp_type || row.type_norm || '未分类', tone: row.tp_type === '异常' ? 'warning' : row.tp_type === '边界' ? 'info' : 'neutral' },
      { text: row.basis_type || '未标注', tone: row.basis_type === '事实' ? 'success' : 'neutral' }
    ]
    return {
      id: `tp:${row.tp_id}`,
      kind: 'tp',
      code: row.tp_id,
      label,
      sub: row.trigger && row.expected ? truncate(row.expected, 110) : undefined,
      badges,
      hasChildren: false,
      childCount: 0,
      tcCount: 0,
      tpCount: 1,
      dot: 'none',
      moduleCode: this.parentOfTestParent(row.ac_id)?.moduleCode ?? 'root'
    }
  }

  tpGroupChildren(rows: RawTpRow[]): NodeSummary[] {
    return rows.map((r) => this.tpSummary(r))
  }

  // ── 树子节点 ──────────────────────────────────────────────────────────────

  childrenOf(id: string, adapter: StoreAdapter): NodeSummary[] {
    if (id === 'root') {
      return [...this.modules.map((m) => this.moduleSummary(m)), ...(this.hasUnmapped ? [this.unmappedModuleSummary()] : [])]
    }
    if (id === 'unmapped') {
      const out: NodeSummary[] = this.unmappedSpecs.map((s) => this.specSummary(s))
      if (this.unmappedReqs.length + this.orphanParents.length > 0) out.push(this.reqGroupSummary('unmapped'))
      return out
    }
    const module = this.moduleById.get(id)
    if (module) return module.submodules.map((s) => this.submoduleSummary(s))
    const sub = this.submoduleById.get(id)
    if (sub) {
      const out = sub.specs.map((s) => this.specSummary(s))
      if (sub.reqs.length > 0) out.push(this.reqGroupSummary(sub.id))
      return out
    }
    if (id.startsWith('reqgroup:')) {
      const subId = id.slice('reqgroup:'.length)
      if (subId === 'unmapped') {
        const tcs = this.raw.tcRows.filter((r) => this.orphanParents.includes(r.parent_tree_id)).map((r) => this.tcSummaryFromRow(r))
        return [...this.unmappedReqs.map((r) => this.reqSummary(r)), ...tcs]
      }
      if (!this.submoduleById.has(subId)) throw new ModelError('not_found', `未找到需求分组：${id}`)
      const reqs = this.reqBySub.get(subId) ?? []
      return reqs.map((r) => this.reqSummary(r))
    }
    const spec = this.specById.get(id)
    if (spec) {
      const out = spec.frs.map((f) => this.frSummary(f))
      for (const ac of spec.orphanAcs) out.push(this.acSummary(ac))
      return out
    }
    const fr = this.frById.get(id)
    if (fr) return fr.acs.map((a) => this.acSummary(a))
    const ac = this.acById.get(id)
    if (ac) {
      const out: NodeSummary[] = []
      if (ac.tpCount > 0) out.push(this.tpGroupSummary(ac.fullId))
      const tcs = adapter.testcasesByParent(ac.fullId)
      for (const tc of tcs) out.push(this.tcSummaryFromRow(tc))
      return out
    }
    const req = this.reqById.get(id)
    if (req) {
      const out: NodeSummary[] = []
      if (req.tpCount > 0) out.push(this.tpGroupSummary(req.reqId))
      const tcs = adapter.testcasesByParent(req.reqId)
      for (const tc of tcs) out.push(this.tcSummaryFromRow(tc))
      return out
    }
    if (id.startsWith('tpgroup:')) {
      const parentId = id.slice('tpgroup:'.length)
      if (!this.acById.has(parentId) && !this.reqById.has(parentId)) throw new ModelError('not_found', `未找到测试点分组：${id}`)
      return this.tpGroupChildren(adapter.testpointsByAc(parentId))
    }
    if (id.startsWith('tc:')) {
      const caseId = id.slice('tc:'.length)
      if (!this.raw.tcRows.some((r) => r.case_id === caseId)) throw new ModelError('not_found', `未找到用例：${caseId}`)
      return []
    }
    if (id.startsWith('tp:')) {
      const tpId = id.slice('tp:'.length)
      const row = adapter.testpoint(tpId)
      if (!row) throw new ModelError('not_found', `未找到测试点：${tpId}`)
      return []
    }
    if (id.startsWith('orphan:')) return []
    throw new ModelError('not_found', `未找到节点：${id}`)
  }

  // ── 详情 ──────────────────────────────────────────────────────────────────

  detail(id: string, adapter: StoreAdapter): Detail {
    if (id === 'root') return this.rootDetail()
    if (id === 'unmapped') return this.unmappedDetail()
    const module = this.moduleById.get(id)
    if (module) return this.moduleDetail(module)
    const sub = this.submoduleById.get(id)
    if (sub) return this.submoduleDetail(sub)
    if (id.startsWith('reqgroup:')) return this.reqGroupDetail(id.slice('reqgroup:'.length))
    if (id.startsWith('tc:')) return this.tcDetail(id.slice('tc:'.length), adapter)
    if (id.startsWith('tp:')) return this.tpDetail(id.slice('tp:'.length), adapter)
    if (id.startsWith('tpgroup:')) return this.tpGroupDetail(id.slice('tpgroup:'.length), adapter)
    const spec = this.specById.get(id)
    if (spec) return this.specDetail(spec)
    const fr = this.frById.get(id)
    if (fr) return this.frDetail(fr)
    const ac = this.acById.get(id)
    if (ac) return this.acDetail(ac, adapter)
    const req = this.reqById.get(id)
    if (req) return this.reqDetail(req, adapter)
    throw new ModelError('not_found', `未找到节点详情：${id}`)
  }

  private rootDetail(): RootDetail {
    const snap = this.globalSnapshot()
    return {
      id: 'root',
      kind: 'root',
      path: [],
      title: this.rootName,
      summary: `${snap.specs} 需求页 / ${snap.frs} FR / ${snap.acs} AC / ${snap.reqs} REQ / ${snap.cases} 用例 / ${snap.testpoints} 测试点`,
      stats: snap
    }
  }

  private unmappedDetail(): ModuleDetail {
    const snap = this.unmappedStats()
    return {
      id: 'unmapped',
      kind: 'module',
      path: [this.rootPathItem],
      title: '未映射',
      code: 'UNMAPPED',
      submodules: [],
      stats: snap,
      note: '这些需求页/需求没有在 taxonomy 或 requirementIds / spec.module 中找到确定归属，未做任何猜测。'
    }
  }

  private moduleDetail(module: ModuleModel): ModuleDetail {
    return {
      id: module.id,
      kind: 'module',
      path: this.ancestorsForModule(module),
      title: module.name,
      code: module.code,
      submodules: module.submodules.map((sub) => {
        const snap = this.subStats(sub)
        return { name: sub.name, code: sub.id, specs: snap.specs, frs: snap.frs, acs: snap.acs, cases: snap.cases, testpoints: snap.testpoints }
      }),
      stats: this.moduleStats(module)
    }
  }

  private submoduleDetail(sub: SubmoduleModel): SubmoduleDetail {
    return {
      id: sub.id,
      kind: 'submodule',
      path: this.ancestorsForSub(sub),
      title: sub.name,
      code: sub.id,
      moduleCode: sub.moduleId,
      domainName: sub.domainName,
      specs: sub.specs.map((s) => ({
        specId: s.specId,
        title: s.title,
        status: s.status,
        frs: s.counts.frs,
        acs: s.counts.acs,
        cases: s.tcCount
      })),
      reqs: sub.reqs.map((r) => ({ reqId: r.reqId, title: r.title, cases: r.tcCount, status: r.status })),
      stats: this.subStats(sub)
    }
  }

  private reqGroupDetail(subId: string): ReqGroupDetail {
    const reqs = subId === 'unmapped' ? this.unmappedReqs : this.reqBySub.get(subId) ?? []
    if (subId !== 'unmapped' && !this.submoduleById.has(subId)) throw new ModelError('not_found', `未找到需求分组：reqgroup:${subId}`)
    const sub = this.submoduleById.get(subId)
    return {
      id: `reqgroup:${subId}`,
      kind: 'reqgroup',
      path: this.ancestorsForReqGroup(subId),
      title: subId === 'unmapped' ? '未映射需求' : '关联需求（REQ）',
      code: subId === 'unmapped' ? 'UNMAPPED' : subId,
      reqs: reqs.map((r) => ({
        reqId: r.reqId,
        title: r.title,
        cases: r.tcCount,
        status: r.status,
        domain: r.functionDomain,
        group: r.functionGroup
      })),
      stats: this.snapshotOf([], reqs)
    }
  }

  private specDetail(spec: SpecModel): SpecDetail {
    const sub = spec.placement.subId ? this.submoduleById.get(spec.placement.subId) : undefined
    return {
      id: spec.specId,
      kind: 'spec',
      path: this.ancestorsForSpec(spec),
      specId: spec.specId,
      title: spec.title,
      summary: spec.summary,
      module: spec.module,
      domain: spec.domain,
      domainName: sub?.domainName ?? '',
      groupName: sub?.name ?? '未映射',
      version: spec.version,
      ...(spec.revisionLabel ? { revisionLabel: spec.revisionLabel } : {}),
      status: spec.status,
      statusLabel: specStatusLabel(spec.status),
      ...(spec.gateStatus ? { gateStatus: spec.gateStatus } : {}),
      counts: {
        frs: spec.counts.frs,
        acs: spec.counts.acs,
        must: spec.counts.must,
        deferred: spec.counts.deferred,
        should: spec.counts.should,
        cases: spec.tcCount,
        testpoints: spec.tpCount,
        brs: spec.counts.brs,
        risks: spec.counts.risks,
        openQuestions: spec.counts.openQuestions
      },
      tags: spec.tags,
      risks: spec.risks.map((r) => ({ id: r.id, desc: r.desc, ...(r.level ? { level: r.level } : {}), ...(r.blast ? { blast: r.blast } : {}) })),
      openQuestions: spec.openQuestions.map((q) => ({ id: q.id, question: q.question, ...(q.owner ? { owner: q.owner } : {}) })),
      requirementIds: spec.requirementIds.map((id) => ({ id, title: this.reqById.get(id)?.title ?? id })),
      placementSource: spec.placement.source,
      alsoIn: spec.placement.alsoIn
    }
  }

  private frDetail(fr: FrModel): FrDetail {
    const spec = this.specById.get(fr.specId)
    return {
      id: fr.fullId,
      kind: 'fr',
      path: this.ancestorsForFr(fr),
      specId: fr.specId,
      specTitle: spec?.title ?? '',
      frId: fr.id,
      title: fr.title,
      text: fr.text,
      ...(fr.tier ? { tier: fr.tier } : {}),
      acCount: fr.acs.length,
      mustAc: fr.mustAc,
      deferredAc: fr.deferredAc,
      cases: fr.tcCount,
      testpoints: fr.tpCount,
      acs: fr.acs.map((a) => ({
        acId: a.fullId,
        text: truncate(a.criteria || a.title || a.expected, 400) || '（未填写验收标准）',
        tier: a.tier,
        cases: a.tcCount,
        testpoints: a.tpCount
      }))
    }
  }

  private acDetail(ac: AcModel, adapter: StoreAdapter): AcDetail {
    const spec = this.specById.get(ac.specId)
    const fr = ac.frId ? this.frById.get(`${ac.specId}#${ac.frId}`) : undefined
    const tpRows = adapter.testpointsByAc(ac.fullId)
    const tcRows = adapter.testcasesByParent(ac.fullId)
    return {
      id: ac.fullId,
      kind: 'ac',
      path: this.ancestorsForAc(ac),
      specId: ac.specId,
      specTitle: spec?.title ?? '',
      frId: ac.frId,
      frTitle: fr?.title ?? '',
      acId: ac.fullId,
      title: ac.title,
      tier: ac.tier,
      channel: ac.channel,
      channelType: ac.channelType,
      criteria: ac.criteria,
      precondition: ac.precondition,
      action: ac.action,
      expected: ac.expected,
      note: ac.note,
      ...(ac.platform ? { platform: ac.platform } : {}),
      ...(ac.blocked ? { blocked: true } : {}),
      brs: ac.brs,
      testpoints: {
        total: tpRows.length,
        byEndpoint: countBy(tpRows, (r) => endpointLabel(r.endpoint_norm, r.endpoint)),
        byType: countBy(tpRows, (r) => r.tp_type || r.type_norm || '未标注'),
        items: tpRows.map((r) => ({
          tpId: r.tp_id,
          trigger: r.trigger,
          expected: r.expected,
          endpoint: endpointLabel(r.endpoint_norm, r.endpoint),
          tpType: r.tp_type || r.type_norm || '',
          basisType: r.basis_type || ''
        }))
      },
      testcases: tcRows.map((r) => this.tcSummaryOf(r)),
      casesTotal: tcRows.length
    }
  }

  private tcSummaryOf(row: RawTcSummaryRow): TcSummary {
    return {
      caseId: row.case_id,
      title: row.title,
      priority: row.priority,
      executionMode: row.execution_mode,
      status: row.status,
      ...(row.test_point ? { testPoint: row.test_point } : {}),
      ...(row.coverage_type ? { coverageType: row.coverage_type } : {})
    }
  }

  private reqDetail(req: ReqModel, adapter: StoreAdapter): ReqDetail {
    const tcRows = adapter.testcasesByParent(req.reqId)
    const tpRows = adapter.testpointsByAc(req.reqId)
    return {
      id: req.reqId,
      kind: 'req',
      path: this.ancestorsForReq(req),
      reqId: req.reqId,
      title: req.title,
      statement: req.statement,
      acceptance: req.acceptance,
      status: req.status,
      statusLabel: reqStatusLabel(req.status),
      moduleCode: req.moduleCode,
      ...(req.moduleName ? { moduleName: req.moduleName } : {}),
      functionDomain: req.functionDomain,
      functionGroup: req.functionGroup,
      issues: req.issues,
      interactionCount: req.interactionCount,
      linkCount: req.linkedCaseIds.length,
      linkedCaseIds: req.linkedCaseIds,
      testcases: tcRows.map((r) => this.tcSummaryOf(r)),
      casesTotal: tcRows.length,
      testpoints: {
        total: tpRows.length,
        byEndpoint: countBy(tpRows, (r) => endpointLabel(r.endpoint_norm, r.endpoint)),
        byType: countBy(tpRows, (r) => r.tp_type || r.type_norm || '未标注')
      }
    }
  }

  private tcDetail(caseId: string, adapter: StoreAdapter): TcDetail {
    const row = adapter.testcase(caseId)
    if (!row) throw new ModelError('not_found', `未找到用例：${caseId}`)
    const rawSteps = parseJson<unknown>(row.steps_json, [])
    const steps: TcStep[] = []
    if (Array.isArray(rawSteps)) {
      rawSteps.forEach((it, idx) => {
        const obj = it && typeof it === 'object' ? (it as Record<string, unknown>) : {}
        steps.push({
          step: typeof obj.step === 'number' || typeof obj.step === 'string' ? obj.step : idx + 1,
          action: asString(obj.action),
          input: asString(obj.input),
          expected: asString(obj.expected)
        })
      })
    }
    const rawRisks = parseJson<unknown>(row.risks, [])
    const risks: string[] = Array.isArray(rawRisks)
      ? rawRisks
          .map((r) => {
            if (typeof r === 'string') return r
            if (r && typeof r === 'object') {
              const o = r as Record<string, unknown>
              return asString(o.desc) || asString(o.text) || asString(o.title) || JSON.stringify(r)
            }
            return ''
          })
          .filter(Boolean)
      : []
    const rawReqIds = parseJson<unknown>(row.req_ids, [])
    const reqIds = asStringArray(rawReqIds).map((id) => ({ id, title: this.reqById.get(id)?.title ?? id }))
    return {
      id: `tc:${row.case_id}`,
      kind: 'tc',
      path: this.parentPathWithSelf(row.parent_tree_id),
      caseId: row.case_id,
      title: row.title,
      priority: row.priority,
      priorityReason: row.priority_reason || '',
      executionMode: row.execution_mode,
      status: row.status,
      caseType: row.case_type || '',
      level: row.level || '',
      designMethod: row.design_method || '',
      environment: row.environment || '',
      preconditions: row.preconditions || '',
      testData: {
        valid: row.test_data_valid || '',
        invalid: row.test_data_invalid || '',
        boundary: row.test_data_boundary || '',
        special: row.test_data_special || ''
      },
      steps,
      expected: {
        functional: row.expected_functional || '',
        data: row.expected_data || '',
        ui: row.expected_ui || '',
        message: row.expected_message || '',
        state: row.expected_state || ''
      },
      postconditions: row.postconditions || '',
      risks,
      reqIds,
      testPoint: row.test_point || '',
      suiteTitle: row.suite_title || row.suite || '',
      moduleName: row.module_name || row.module || '',
      subModule: row.sub_module || '',
      coverageType: row.coverage_type || '',
      system: row.system || '',
      parentTreeId: row.parent_tree_id
    }
  }

  private tpDetail(tpId: string, adapter: StoreAdapter): TpDetail {
    const row = adapter.testpoint(tpId)
    if (!row) throw new ModelError('not_found', `未找到测试点：${tpId}`)
    return {
      id: `tp:${row.tp_id}`,
      kind: 'tp',
      path: [...this.parentPathWithSelf(row.ac_id), this.tpGroupItem(row.ac_id)],
      tpId: row.tp_id,
      acId: row.ac_id,
      trigger: row.trigger,
      sampleData: row.sample_data,
      expected: row.expected,
      basis: row.basis,
      basisType: row.basis_type,
      failureImpact: row.failure_impact,
      endpoint: endpointLabel(row.endpoint_norm, row.endpoint),
      tpType: row.tp_type,
      typeNorm: row.type_norm,
      endpointNorm: row.endpoint_norm,
      submoduleId: row.parent_id,
      source: row.source
    }
  }

  private tpGroupDetail(parentId: string, adapter: StoreAdapter): TpGroupDetail {
    if (!this.acById.has(parentId) && !this.reqById.has(parentId)) {
      throw new ModelError('not_found', `未找到测试点分组：tpgroup:${parentId}`)
    }
    const rows = adapter.testpointsByAc(parentId)
    return {
      id: `tpgroup:${parentId}`,
      kind: 'tpgroup',
      path: this.parentPathWithSelf(parentId),
      title: `测试点 ${rows.length}`,
      code: 'TP',
      acId: parentId,
      total: rows.length,
      byEndpoint: countBy(rows, (r) => endpointLabel(r.endpoint_norm, r.endpoint)),
      byType: countBy(rows, (r) => r.tp_type || r.type_norm || '未标注'),
      byBasis: countBy(rows, (r) => r.basis_type || '未标注'),
      items: rows.map((r) => ({
        tpId: r.tp_id,
        trigger: r.trigger,
        expected: r.expected,
        endpoint: endpointLabel(r.endpoint_norm, r.endpoint),
        tpType: r.tp_type || r.type_norm || '',
        basisType: r.basis_type || ''
      }))
    }
  }

  // ── 搜索 ──────────────────────────────────────────────────────────────────

  private buildSearchIndex(): SearchEntry[] {
    const entries: SearchEntry[] = []
    const push = (nodeId: string, kind: NodeKind, code: string, label: string, body: string, path: PathItem[]) => {
      const lc = code.toLowerCase()
      const ll = label.toLowerCase()
      const lb = body.toLowerCase()
      entries.push({
        nodeId,
        kind,
        code,
        label,
        body,
        path,
        kindBias: KIND_BIAS[kind] ?? 0,
        lc,
        ll,
        lb,
        lhay: `${lc} ${ll} ${lb}`
      })
    }
    for (const spec of this.specs) {
      const specPath = this.ancestorsForSpec(spec)
      push(
        spec.specId,
        'spec',
        spec.specId,
        truncate(spec.title, 160),
        `${spec.specId} ${spec.summary} ${spec.module} ${spec.domain} ${spec.tags.join(' ')}`,
        specPath
      )
      for (const fr of spec.frs) {
        const frPath = [...specPath, this.specItem(spec)]
        push(fr.fullId, 'fr', fr.fullId, truncate(fr.title || fr.text, 160), `${fr.id} ${fr.text}`, frPath)
        for (const ac of fr.acs) {
          const acPath = [...frPath, this.frItem(fr)]
          const label = oneLine(ac.criteria) || oneLine(ac.title) || oneLine(ac.expected) || '（未填写验收标准）'
          push(ac.fullId, 'ac', ac.fullId, truncate(label, 180), `${ac.id} ${ac.title} ${ac.criteria} ${ac.expected}`, acPath)
        }
      }
      for (const ac of spec.orphanAcs) {
        const acPath = [...specPath, this.specItem(spec)]
        const label = oneLine(ac.criteria) || oneLine(ac.title) || oneLine(ac.expected) || '（未填写验收标准）'
        push(ac.fullId, 'ac', ac.fullId, truncate(label, 180), `${ac.id} ${ac.title} ${ac.criteria} ${ac.expected}`, acPath)
      }
    }
    for (const req of this.reqById.values()) {
      push(req.reqId, 'req', req.reqId, truncate(req.title, 160), `${req.reqId} ${req.statement} ${req.acceptance}`, this.ancestorsForReq(req))
    }
    for (const row of this.raw.tcRows) {
      const path = this.parentPathWithSelf(row.parent_tree_id)
      push(
        `tc:${row.case_id}`,
        'tc',
        row.case_id,
        truncate(row.title || row.case_id, 160),
        `${row.case_id} ${row.test_point} ${row.coverage_type} ${row.priority} ${row.execution_mode}`,
        path
      )
    }
    return entries
  }

  private ensureSearchIndex(): SearchEntry[] {
    if (!this.searchEntries) this.searchEntries = this.buildSearchIndex()
    return this.searchEntries
  }

  search(qRaw: string, limitRaw?: number): { q: string; total: number; tookMs: number; hits: SearchHit[] } {
    const t0 = Date.now()
    const q = asString(qRaw).trim()
    if (!q) return { q: '', total: 0, tookMs: Date.now() - t0, hits: [] }
    const qLower = oneLine(q).toLowerCase()
    const tokens = qLower.split(/\s+/).filter(Boolean).slice(0, 8)
    if (tokens.length === 0) return { q, total: 0, tookMs: Date.now() - t0, hits: [] }
    const limit = Math.min(100, Math.max(1, Number.isFinite(Number(limitRaw)) ? Math.floor(Number(limitRaw)) : 30))
    const entries = this.ensureSearchIndex()
    const matched: { entry: SearchEntry; score: number }[] = []
    for (const entry of entries) {
      let ok = true
      for (const t of tokens) {
        if (!entry.lhay.includes(t)) {
          ok = false
          break
        }
      }
      if (!ok) continue
      let score = entry.kindBias
      if (entry.lc === qLower) score += 1000
      else if (entry.lc.startsWith(qLower)) score += 400
      else if (entry.lc.includes(qLower)) score += 250
      if (entry.ll === qLower) score += 500
      else if (entry.ll.startsWith(qLower)) score += 200
      else if (entry.ll.includes(qLower)) score += 120
      for (const t of tokens) {
        if (entry.lc.includes(t)) score += 60
        if (entry.ll.includes(t)) score += 30
        if (entry.lb.includes(t)) score += 10
      }
      matched.push({ entry, score })
    }
    matched.sort((a, b) => {
      if (b.score !== a.score) return b.score - a.score
      const ka = KIND_ORDER[a.entry.kind] ?? 9
      const kb = KIND_ORDER[b.entry.kind] ?? 9
      if (ka !== kb) return ka - kb
      if (a.entry.code.length !== b.entry.code.length) return a.entry.code.length - b.entry.code.length
      return a.entry.code.localeCompare(b.entry.code)
    })
    const hits: SearchHit[] = matched.slice(0, limit).map(({ entry, score }) => ({
      nodeId: entry.nodeId,
      kind: entry.kind,
      code: entry.code,
      label: entry.label,
      snippet: this.snippetFor(entry, tokens, qLower),
      path: entry.path,
      score
    }))
    return { q, total: matched.length, tookMs: Date.now() - t0, hits }
  }

  private snippetFor(entry: SearchEntry, tokens: string[], qLower: string): string {
    const source = entry.body || entry.label
    const lower = source.toLowerCase()
    let pos = -1
    for (const t of [qLower, ...tokens]) {
      const p = lower.indexOf(t)
      if (p >= 0) {
        pos = p
        break
      }
    }
    if (pos < 0) return truncate(entry.label, 140)
    const start = Math.max(0, pos - 36)
    const end = Math.min(source.length, pos + 96)
    const text = oneLine(source.slice(start, end))
    return `${start > 0 ? '…' : ''}${text}${end < source.length ? '…' : ''}`
  }

  // ── 统计 ──────────────────────────────────────────────────────────────────

  statsData(db: DbInfo): StatsData {
    const raw = this.raw
    const specStatusMap = new Map<string, number>()
    const specGateMap = new Map<string, number>()
    const tierMap = new Map<string, number>()
    const channelMap = new Map<string, number>()
    for (const spec of this.specs) {
      bump(specStatusMap, spec.status || 'unknown')
      bump(specGateMap, spec.gateStatus || 'none')
    }
    for (const ac of this.allAcs) {
      bump(tierMap, ac.tier || 'none')
      bump(channelMap, ac.channelType || 'none')
    }
    const tcStatusMap = new Map<string, number>()
    for (const r of raw.tcStatus) if (r.count > 0) tcStatusMap.set(r.key || 'unknown', r.count)
    const tcPriorityMap = new Map<string, number>()
    for (const r of raw.tcPriority) if (r.count > 0) tcPriorityMap.set(r.key || 'unknown', r.count)
    const tcExecMap = new Map<string, number>()
    for (const r of raw.tcExecution) if (r.count > 0) tcExecMap.set(r.key || 'unknown', r.count)

    const acTotal = this.allAcs.length
    const acWithCases = this.allAcs.filter((a) => a.tcCount > 0).length
    const acWithTestpoints = this.allAcs.filter((a) => a.tpCount > 0).length
    const acWithCasesOrTp = this.allAcs.filter((a) => a.tcCount > 0 || a.tpCount > 0).length
    const specsMapped = this.specs.length - this.unmappedSpecs.length
    const totalFrs = this.specs.reduce((n, s) => n + s.counts.frs, 0)
    const totalBrs = this.specs.reduce((n, s) => n + s.counts.brs, 0)
    return {
      db,
      counts: {
        specs: this.specs.length,
        frs: totalFrs,
        acs: acTotal,
        reqs: this.reqById.size,
        brs: totalBrs,
        testcases: raw.tcRows.length || raw.tcMounted.total,
        testpoints: raw.tpMounted.total,
        testcaseSpecMounted: raw.tcMounted.spec,
        testcaseReqMounted: raw.tcMounted.req,
        testpointOnAc: raw.tpMounted.ac,
        testpointOnReq: raw.tpMounted.req,
        modules: this.modules.length,
        submodules: this.submoduleById.size
      },
      specStatus: sortedStats(specStatusMap, specStatusLabel, specStatusTone, ['draft', 'reviewing', 'must-blocked', 'approved']),
      specGate: sortedStats(specGateMap, (k) => (k === 'none' ? '未记录' : gateStatusLabel(k)), (k) => (k === 'none' ? 'neutral' : gateStatusTone(k)), [
        'none',
        'must-pass',
        'must-pass-with-deps',
        'must-blocked'
      ]),
      acTier: sortedStats(tierMap, (k) => (k === 'none' ? '未分档' : tierLabel(k)), (k) => (k === 'none' ? 'neutral' : tierTone(k)), ['must', 'should', 'deferred', 'none']),
      acChannel: sortedStats(channelMap, channelLabel),
      tcStatus: sortedStats(tcStatusMap, tcStatusLabel, tcStatusTone, ['draft', 'reviewed', 'executed', 'blocked']),
      tcPriority: sortedStats(tcPriorityMap, (k) => k, priorityTone, PRIORITY_ORDER),
      tcExecution: sortedStats(tcExecMap, (k) => k, execTone, EXEC_ORDER),
      coverage: {
        acTotal,
        acWithCases,
        acWithTestpoints,
        acWithCasesOrTp,
        acCoveredPct: acTotal > 0 ? Math.round((acWithCasesOrTp / acTotal) * 1000) / 10 : 0,
        specPlacements: specsMapped,
        specsMapped,
        specsUnmapped: this.unmappedSpecs.length,
        reqsMapped: this.reqById.size - this.unmappedReqs.length,
        reqsUnmapped: this.unmappedReqs.length,
        unmappedSpecIds: this.unmappedSpecs.map((s) => s.specId)
      },
      modules: this.modules.map((m) => {
        const snap = this.moduleStats(m)
        return {
          code: m.id,
          name: m.name,
          submodules: m.submodules.length,
          specs: snap.specs,
          frs: snap.frs,
          acs: snap.acs,
          cases: snap.cases,
          testpoints: snap.testpoints
        }
      })
    }
  }
}

export function buildModel(raw: RawStoreData, taxonomy: ParsedTaxonomy): ReqModelIndex {
  return new ReqModelIndex(raw, taxonomy)
}
