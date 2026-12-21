// 面板 <-> Worker 的请求/响应契约与共享数据类型。
// 该文件不依赖 Node API，可同时被 worker、面板 bundle 与预览 harness 引用。

export type NodeKind =
  | 'root'
  | 'module'
  | 'submodule'
  | 'spec'
  | 'fr'
  | 'ac'
  | 'reqgroup'
  | 'req'
  | 'tc'
  | 'tpgroup'
  | 'tp'

export type BadgeTone =
  | 'neutral'
  | 'accent'
  | 'info'
  | 'success'
  | 'warning'
  | 'danger'
  | 'violet'
  | 'must'
  | 'deferred'
  | 'should'
  | 'p0'
  | 'p1'
  | 'p2'
  | 'p3'
  | 'auto'
  | 'manual'
  | 'semi'
  | 'draft'
  | 'reviewing'
  | 'blocked'

export interface Badge {
  text: string
  tone?: BadgeTone
  title?: string
}

export type DotTone = 'ok' | 'partial' | 'bad' | 'none'

export interface NodeSummary {
  id: string
  kind: NodeKind
  /** 短编号：SPEC-AUTH-ACCOUNT / FR-1 / AC-2 / TC-XXX-001 / REQ-XXX-001 / TP-XXX-001 */
  code?: string
  /** 主标题（卡片正文，面板按 kind 做行数截断） */
  label: string
  /** 副标题（可选） */
  sub?: string
  badges?: Badge[]
  hasChildren: boolean
  childCount: number
  /** 子树中的用例总数（用于 lens=用例 过滤与计数展示） */
  tcCount: number
  /** 子树中的测试点总数 */
  tpCount: number
  /** 覆盖状态点：ok=有用例 / partial=仅测试点 / bad=无覆盖 / none=不适用 */
  dot?: DotTone
  /** 所属模块（hierarchy module id，如 icc/ACCOUNT），面板按它给分支着色 */
  moduleCode?: string
}

export interface PathItem {
  id: string
  label: string
  kind: NodeKind
}

export interface ErrorInfo {
  code: string
  message: string
  dbPath?: string
  detail?: string
}

export interface DbInfo {
  path: string
  exists: boolean
  sizeBytes: number
  mtimeMs: number
  walSizeBytes: number
  /** true 表示当前读的是复制到临时目录的只读快照（仅在只读直连失败时回退） */
  snapshot: boolean
  driver: 'node:sqlite' | 'sqlite3-cli'
  taxonomyPath: string
  taxonomyLoaded: boolean
  loadedAt: number
  loadMs: number
}

export interface StatusCount {
  key: string
  label: string
  count: number
  tone?: BadgeTone
}

export interface StatsData {
  db: DbInfo
  counts: {
    specs: number
    frs: number
    acs: number
    reqs: number
    brs: number
    testcases: number
    testpoints: number
    testcaseSpecMounted: number
    testcaseReqMounted: number
    testpointOnAc: number
    testpointOnReq: number
    modules: number
    submodules: number
  }
  specStatus: StatusCount[]
  specGate: StatusCount[]
  acTier: StatusCount[]
  acChannel: StatusCount[]
  tcStatus: StatusCount[]
  tcPriority: StatusCount[]
  tcExecution: StatusCount[]
  coverage: {
    acTotal: number
    acWithCases: number
    acWithTestpoints: number
    acWithCasesOrTp: number
    acCoveredPct: number
    specPlacements: number
    specsMapped: number
    specsUnmapped: number
    reqsMapped: number
    reqsUnmapped: number
    unmappedSpecIds: string[]
  }
  modules: {
    code: string
    name: string
    submodules: number
    specs: number
    frs: number
    acs: number
    cases: number
    testpoints: number
  }[]
}

export type StatsOutput = ({ ok: true } & StatsData) | { ok: false; error: ErrorInfo }

export interface TreeRootOutputOk {
  ok: true
  root: NodeSummary
  children: NodeSummary[]
  db: DbInfo
  generatedAt: number
}

export type TreeRootOutput = TreeRootOutputOk | { ok: false; error: ErrorInfo }

export interface TreeChildrenInput {
  id: string
}

export type TreeChildrenOutput =
  | { ok: true; id: string; children: NodeSummary[]; total: number }
  | { ok: false; error: ErrorInfo }

export interface DetailInput {
  id: string
}

export interface TcSummary {
  caseId: string
  title: string
  priority: string
  executionMode: string
  status: string
  testPoint?: string
  coverageType?: string
}

/** 引用一个需求（REQ）：id + 展示名。title 取 reqById.title，找不到时回退为 id。 */
export interface ReqRef {
  id: string
  title: string
}

export interface DeviceStat {
  key: string
  count: number
}

export interface WithPath {
  id: string
  kind: NodeKind
  /** 不含自身，从根到父节点的祖先路径 */
  path: PathItem[]
}

export interface StatsSnapshot {
  specs: number
  frs: number
  acs: number
  reqs: number
  cases: number
  testpoints: number
  brs: number
  mustAc: number
  deferredAc: number
  mustCovered: number
}

export interface RootDetail extends WithPath {
  kind: 'root'
  title: string
  summary: string
  stats: StatsSnapshot
}

export interface ModuleDetail extends WithPath {
  kind: 'module'
  title: string
  code: string
  submodules: { name: string; code: string; specs: number; frs: number; acs: number; cases: number; testpoints: number }[]
  stats: StatsSnapshot
  note?: string
}

export interface SubmoduleDetail extends WithPath {
  kind: 'submodule'
  title: string
  code: string
  moduleCode: string
  domainName: string
  specs: { specId: string; title: string; status: string; frs: number; acs: number; cases: number }[]
  reqs: { reqId: string; title: string; cases: number; status: string }[]
  stats: StatsSnapshot
}

export interface ReqGroupDetail extends WithPath {
  kind: 'reqgroup'
  title: string
  code: string
  reqs: { reqId: string; title: string; cases: number; status: string; domain: string; group: string }[]
  stats: StatsSnapshot
}

export interface SpecDetail extends WithPath {
  kind: 'spec'
  specId: string
  title: string
  summary: string
  module: string
  domain: string
  domainName: string
  groupName: string
  version: string
  revisionLabel?: string
  status: string
  statusLabel: string
  gateStatus?: string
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
  tags: string[]
  risks: { id: string; desc: string; level?: string; blast?: string }[]
  openQuestions: { id: string; question: string; owner?: string }[]
  /** 关联需求：{id,title}，title 为需求名（缺名时回退 id），面板展示名并支持点击跳转 */
  requirementIds: ReqRef[]
  placementSource: string
  alsoIn: { subId: string; label: string }[]
}

export interface FrDetail extends WithPath {
  kind: 'fr'
  specId: string
  specTitle: string
  frId: string
  title: string
  text: string
  tier?: string
  acCount: number
  mustAc: number
  deferredAc: number
  cases: number
  testpoints: number
  acs: { acId: string; text: string; tier: string; cases: number; testpoints: number }[]
}

export interface BrBrief {
  id: string
  title: string
  rule: string
  brType?: string
  appliesTo?: string
}

export interface AcDetail extends WithPath {
  kind: 'ac'
  specId: string
  specTitle: string
  frId: string
  frTitle: string
  acId: string
  title: string
  tier: string
  channel: string
  channelType: string
  criteria: string
  precondition: string
  action: string
  expected: string
  note: string
  platform?: string
  blocked?: boolean
  brs: BrBrief[]
  testpoints: {
    total: number
    byEndpoint: DeviceStat[]
    byType: DeviceStat[]
    items: { tpId: string; trigger: string; expected: string; endpoint: string; tpType: string; basisType: string }[]
  }
  testcases: TcSummary[]
  casesTotal: number
}

export interface ReqDetail extends WithPath {
  kind: 'req'
  reqId: string
  title: string
  statement: string
  acceptance: string
  status: string
  statusLabel: string
  moduleCode: string
  moduleName?: string
  functionDomain: string
  functionGroup: string
  issues: string[]
  interactionCount: number
  linkCount: number
  linkedCaseIds: string[]
  testcases: TcSummary[]
  casesTotal: number
  testpoints: {
    total: number
    byEndpoint: DeviceStat[]
    byType: DeviceStat[]
  }
}

export interface TcStep {
  step: number | string
  action: string
  input: string
  expected: string
}

export interface TcDetail extends WithPath {
  kind: 'tc'
  caseId: string
  title: string
  priority: string
  priorityReason: string
  executionMode: string
  status: string
  caseType: string
  level: string
  designMethod: string
  environment: string
  preconditions: string
  testData: { valid: string; invalid: string; boundary: string; special: string }
  steps: TcStep[]
  expected: { functional: string; data: string; ui: string; message: string; state: string }
  postconditions: string
  risks: string[]
  /** 关联需求：{id,title}，title 为需求名（缺名时回退 id），面板展示名并支持点击跳转 */
  reqIds: ReqRef[]
  testPoint: string
  suiteTitle: string
  moduleName: string
  subModule: string
  coverageType: string
  system: string
  parentTreeId: string
}

export interface TpDetail extends WithPath {
  kind: 'tp'
  tpId: string
  acId: string
  trigger: string
  sampleData: string
  expected: string
  basis: string
  basisType: string
  failureImpact: string
  endpoint: string
  tpType: string
  typeNorm: string
  endpointNorm: string
  submoduleId: string
  source: string
}

export interface TpGroupDetail extends WithPath {
  kind: 'tpgroup'
  title: string
  code: string
  acId: string
  total: number
  byEndpoint: DeviceStat[]
  byType: DeviceStat[]
  byBasis: DeviceStat[]
  items: { tpId: string; trigger: string; expected: string; endpoint: string; tpType: string; basisType: string }[]
}

export type Detail =
  | RootDetail
  | ModuleDetail
  | SubmoduleDetail
  | ReqGroupDetail
  | SpecDetail
  | FrDetail
  | AcDetail
  | ReqDetail
  | TcDetail
  | TpDetail
  | TpGroupDetail

export type DetailOutput = { ok: true; detail: Detail } | { ok: false; error: ErrorInfo }

export interface SearchHit {
  nodeId: string
  kind: NodeKind
  code?: string
  label: string
  snippet: string
  /** 从根到命中节点的祖先路径（不含自身），面板用于展开祖先并定位 */
  path: PathItem[]
  score: number
}

export interface SearchInput {
  q: string
  limit?: number
}

export type SearchOutput =
  | { ok: true; q: string; total: number; tookMs: number; hits: SearchHit[] }
  | { ok: false; error: ErrorInfo }

export interface StatsInput {
  /** true 时强制重新加载数据库 */
  refresh?: boolean
}

export interface OpenEditorInput {
  /** 预留：将来可指定工作区，当前忽略（按聚焦 → 默认路径 → 任意本地工作区选择） */
  workspaceId?: string
}

export type OpenEditorOutput =
  | {
      ok: true
      opened: true
      workspaceId: string
      workspacePath: string
      /** 传给 editor.open 的相对工作区根路径（.reqmind.reqmap） */
      relativePath: string
      /** 占位文件的绝对路径 */
      path: string
      created: boolean
    }
  | { ok: false; error: ErrorInfo }

declare module 'orca' {
  interface PluginRequests {
    stats: { input?: StatsInput; output: StatsOutput }
    'tree.root': { input?: Record<string, never>; output: TreeRootOutput }
    'tree.children': { input: TreeChildrenInput; output: TreeChildrenOutput }
    'node.detail': { input: DetailInput; output: DetailOutput }
    search: { input: SearchInput; output: SearchOutput }
    'open.editor': { input?: OpenEditorInput; output: OpenEditorOutput }
  }
}
