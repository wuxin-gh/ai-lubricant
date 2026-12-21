// 需求用例导图面板：React 18 + @xyflow/react 思维导图 + 右侧详情抽屉 + 防抖搜索。
import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import {
  Background,
  BackgroundVariant,
  Handle,
  MiniMap,
  Panel as FlowPanel,
  Position,
  ReactFlow,
  ReactFlowProvider,
  useReactFlow,
  useOnViewportChange
} from '@xyflow/react'
import type { Edge, NodeProps, NodeTypes } from '@xyflow/react'
import '@xyflow/react/dist/style.css'
import './styles.css'
import type {
  AcDetail,
  Badge,
  Detail,
  DetailOutput,
  ErrorInfo,
  FrDetail,
  ModuleDetail,
  NodeKind,
  NodeSummary,
  PathItem,
  ReqDetail,
  RootDetail,
  SearchHit,
  SearchOutput,
  SpecDetail,
  StatsData,
  StatsOutput,
  SubmoduleDetail,
  TcDetail,
  TpDetail,
  TpGroupDetail,
  TreeChildrenOutput,
  TreeRootOutput,
  OpenEditorOutput
} from '../protocol.ts'
import { applyTheme, errorFromUnknown, isEditorFrame, pluginRequest, startDocumentHandshake, subscribeTheme } from './api.ts'
import { buildModuleColors, computeFlow, estimateFitZoom, KIND_LABEL, nodeSize, WIDE_SCALE } from './layout.ts'
import type { Lens, MindFlowNode } from './layout.ts'

// ── 错误与格式化辅助 ────────────────────────────────────────────────────────

function toErrorInfo(err: unknown, fallbackCode = 'unavailable'): ErrorInfo {
  if (err && typeof err === 'object' && 'message' in err) {
    const e = err as Partial<ErrorInfo> & { detail?: string }
    return {
      code: typeof e.code === 'string' && e.code ? e.code : fallbackCode,
      message: typeof e.message === 'string' ? e.message : String(err),
      ...(e.dbPath ? { dbPath: e.dbPath } : {}),
      ...(e.detail ? { detail: e.detail } : {})
    }
  }
  return { code: fallbackCode, message: String(err) }
}

function fmtNum(n: number): string {
  return n.toLocaleString('en-US')
}

function fmtBytes(n: number): string {
  if (!n) return '0 B'
  if (n < 1024) return `${n} B`
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KiB`
  return `${(n / 1024 / 1024).toFixed(1)} MiB`
}

function fmtTime(ms: number): string {
  if (!ms) return '-'
  try {
    const d = new Date(ms)
    const p = (x: number) => String(x).padStart(2, '0')
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
  } catch {
    return '-'
  }
}

const KIND_GLYPH: Record<NodeKind, string> = {
  root: '◉',
  module: '▦',
  submodule: '▤',
  spec: '▣',
  fr: '◆',
  ac: '✓',
  reqgroup: '▧',
  req: '◇',
  tc: '▶',
  tpgroup: '✦',
  tp: '✧'
}

function tierTone(tier: string): string {
  if (tier === 'must') return 'must'
  if (tier === 'should') return 'should'
  if (tier === 'deferred') return 'deferred'
  return 'neutral'
}
function tierText(tier: string): string {
  if (tier === 'must') return '必须'
  if (tier === 'should') return '应当'
  if (tier === 'deferred') return '延后'
  return tier || '未分档'
}
function prioTone(p: string): string {
  return p === 'P0' ? 'p0' : p === 'P1' ? 'p1' : p === 'P2' ? 'p2' : p === 'P3' ? 'p3' : 'neutral'
}

/**
 * 估算徽章换行后额外需要的高度（行高），用估算字符宽度模拟 flex-wrap。
 * 与实际渲染对齐关键参数（侧栏/宽屏 两套徽章字号 + 卡片左右 padding、间距），
 * 宁可略微高估，避免徽章多的卡片溢出卡片边界。
 */
function badgeMetrics(scale: number): { padX: number; gap: number; em: number; rowH: number } {
  const wide = scale >= WIDE_SCALE
  return { padX: wide ? 14 : 12, gap: wide ? 4 : 3, em: wide ? 10.5 : 9.5, rowH: wide ? 23 : 20 }
}
/**
 * 徽章换行后额外需要的高度。关键点：徽章容器宽度 = 卡片宽 − 左右 padding − 右下角折叠按钮宽（
 * 按钮与徽章在同一行、靠右，先占一段宽度），扣掉后才是徽章可用的换行宽度。宁可略微保守（少算宽度、多算行数），
 * 保证徽章多的卡片不会被卡片边界裁切。
 */
function extraBadgeRowsHeight(s: NodeSummary, scale: number): number {
  const badges = s.badges ?? []
  if (badges.length === 0) return 0
  const { padX, gap, em, rowH } = badgeMetrics(scale)
  const wide = scale >= WIDE_SCALE
  const cardW = nodeSize(s.kind, scale).w
  const pad = wide ? 28 : 24
  const toggle = s.hasChildren ? (wide ? 42 : 34) : 0
  const contW = cardW - pad - toggle
  // 逐字符估宽：CJK 约 1.0em，ASCII 约 0.62em；宁可略微高估，保证换行数量不遗漏
  const textW = (t: string): number => {
    let w = 0
    for (const ch of t) w += ch.charCodeAt(0) > 0xff ? em * 1.05 : em * 0.62
    return w + padX
  }
  const widths = badges.map((b) => textW(b.text))
  let lineW = 0
  let rows = 1
  for (const w of widths) {
    if (lineW === 0) {
      lineW = w
    } else if (lineW + gap + w <= contW) {
      lineW += gap + w
    } else {
      rows += 1
      lineW = w
    }
  }
  return (rows - 1) * rowH
}

// ── 自定义节点卡片 ──────────────────────────────────────────────────────────

const NodeCard = React.memo(function NodeCard({ data }: NodeProps<MindFlowNode>) {
  const { summary: s, color, expanded, loading, selected, onPath, dimmed, cardScale, heightBonus, focusHint, onToggle, onSelect, onFocus } = data
  const size = nodeSize(s.kind, cardScale ?? 1)
  const cardH = size.h + (heightBonus ?? 0)
  const handleToggle = (e: React.MouseEvent) => {
    e.stopPropagation()
    if (s.hasChildren && !loading) onToggle(s.id)
  }
  const badges = s.badges ?? []
  const denseLeaf = (cardScale ?? 1) >= WIDE_SCALE && DENSE_LEAF_KINDS.has(s.kind)
  return (
    <div
      className={`mm-card mm-kind-${s.kind}${denseLeaf ? ' is-dense' : ''}${selected ? ' is-selected' : ''}${onPath ? ' is-path' : ''}${dimmed ? ' is-dimmed' : ''}`}
      style={{ width: size.w, height: cardH, ['--mm-branch' as string]: color } as React.CSSProperties}
      onClick={() => onSelect(s.id)}
      onDoubleClick={(e) => {
        e.stopPropagation()
        onFocus(s.id)
      }}
      data-node-id={s.id}
      data-kind={s.kind}
      title={s.label}
    >
      <Handle type="target" position={Position.Left} className="mm-handle" isConnectable={false} />
      <span className="mm-card-bar" />
      <div className="mm-card-head">
        <span className="mm-kind-chip">
          <span className="mm-kind-glyph">{KIND_GLYPH[s.kind]}</span>
          {KIND_LABEL[s.kind]}
        </span>
        {s.code && s.code !== s.label && <span className="mm-code">{s.code}</span>}
        <span className="mm-spacer" />
        {s.dot && s.dot !== 'none' && (
          <span
            className={`mm-dot mm-dot-${s.dot}`}
            title={s.dot === 'ok' ? '有用例覆盖' : s.dot === 'partial' ? '仅测试点，无用例' : '未覆盖'}
          />
        )}
      </div>
      <div className="mm-label">{s.label}</div>
      {s.sub && !denseLeaf && <div className="mm-sub">{s.sub}</div>}
      {(!denseLeaf || s.hasChildren) && (
        <div className="mm-card-foot">
          <div className="mm-badges">
            {badges.map((b, i) => (
              <span key={i} className={`mm-badge tone-${b.tone ?? 'neutral'}`} title={b.title}>
                {b.text}
              </span>
            ))}
          </div>
          {s.hasChildren && (
            <button
              type="button"
              className={`mm-toggle${expanded ? ' is-open' : ''}`}
              onClick={handleToggle}
              title={s.hasChildren ? (expanded ? '收起' : `展开（${s.childCount}）`) : undefined}
              data-toggle-id={s.id}
              aria-label={expanded ? '收起' : '展开'}
            >
              {loading ? (
                <span className="mm-spinner mm-spinner-xs" />
              ) : (
                <span className="mm-toggle-icon">{expanded ? '−' : '+'}</span>
              )}
              <span className="mm-toggle-count">{s.childCount}</span>
            </button>
          )}
        </div>
      )}
      <Handle type="source" position={Position.Right} className="mm-handle" isConnectable={false} />
    </div>
  )
})

/** 宽屏下 FR / AC / REQ / 用例压成紧凑行；测试点须保留触发条件、预期与全部徽章。 */
const DENSE_LEAF_KINDS = new Set<NodeKind>(['fr', 'ac', 'req', 'tc'])

const nodeTypes: NodeTypes = { mind: NodeCard as unknown as NodeTypes[string] }

// ── 树状态 ──────────────────────────────────────────────────────────────────

interface TreeState {
  rootId: string | null
  nodes: Record<string, NodeSummary>
  children: Record<string, string[]>
  parentOf: Record<string, string>
  expanded: Record<string, boolean>
  loading: Record<string, boolean>
}

const EMPTY_TREE: TreeState = {
  rootId: null,
  nodes: {},
  children: {},
  parentOf: {},
  expanded: {},
  loading: {}
}

type FitTarget = { mode: 'all' } | { mode: 'node'; id: string }

/** 编辑区首屏 root 下展示的模块数上限：按 taxonomy 顺序取前 N 个模块，其余收进 root 的「+N」；其中一个展开为示范分支 */
const FOCUS_MODULE_COUNT = 3
/** 编辑区首屏示范分支最多展开多少个 FR：超过则只展开到需求页，避免首屏缩成一团 */
const FOCUS_MAX_FRS = 12
/** 侧栏首屏展开到子模块层时，至少保留的可读缩放（低于此值就不再继续展开更多模块） */
const SIDEBAR_MIN_FIT_ZOOM = 0.28
/** 侧栏首屏至少展开到子模块层的模块数量（保证一打开就能看到模块 / 子模块结构） */
const SIDEBAR_MIN_EXPANDED_MODULES = 5

function Panel() {
  const rf = useReactFlow()
  const [stats, setStats] = useState<StatsData | null>(null)
  const [tree, setTree] = useState<TreeState>(EMPTY_TREE)
  const treeRef = useRef<TreeState>(EMPTY_TREE)
  const pendingChildren = useRef<Record<string, Promise<string[] | null>>>({})
  const [error, setError] = useState<ErrorInfo | null>(null)
  const [booting, setBooting] = useState(true)
  const [toast, setToast] = useState<string | null>(null)
  const toastTimer = useRef<number | null>(null)

  const [selectedId, setSelectedId] = useState<string | null>(null)
  const selectedRef = useRef<string | null>(null)
  const detailCache = useRef<Record<string, Detail>>({})
  const [detail, setDetail] = useState<Detail | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)
  const [detailError, setDetailError] = useState<ErrorInfo | null>(null)

  const [query, setQuery] = useState('')
  const [searchOpen, setSearchOpen] = useState(false)
  const [searchLoading, setSearchLoading] = useState(false)
  const [searchRes, setSearchRes] = useState<Extract<SearchOutput, { ok: true }> | null>(null)
  const [searchError, setSearchError] = useState<ErrorInfo | null>(null)
  const [activeHit, setActiveHit] = useState(0)
  const searchSeq = useRef(0)
  const searchInputRef = useRef<HTMLInputElement | null>(null)

  const [lens, setLens] = useState<Lens>('all')
  const [theme, setTheme] = useState<'dark' | 'light'>(() =>
    document.documentElement.dataset.theme === 'light' ? 'light' : 'dark'
  )
  const [zoom, setZoom] = useState(1)
  const [tips, setTips] = useState(false)
  // 画布上的可见开关（对应此前只有图标、看不出用途的 React Flow Controls 与 MiniMap）
  const [miniMapOn, setMiniMapOn] = useState(true)
  const [mapCtlOn, setMapCtlOn] = useState(true)
  const [editorMode] = useState<boolean>(() => isEditorFrame())
  // 宽屏模式：编辑区始终宽屏；侧栏面板按窗口宽度决定（窄屏保持原紧凑尺寸）
  const [wide, setWide] = useState<boolean>(() => isEditorFrame() || (typeof window !== 'undefined' && window.innerWidth >= 1400))
  const wideRef = useRef(wide)
  wideRef.current = wide
  const [openState, setOpenState] = useState<'idle' | 'busy'>('idle')
  const pendingFit = useRef<FitTarget | null>(null)
  const fitTimer = useRef<number | null>(null)
  const alive = useRef(true)
  // 每次 loadInitial 递增的代数：自动展开函数在 await 后校对代数，避免旧的一次自动展开
  // 在用户已点「刷新」回到干净概览后又把节点展开。
  const loadGen = useRef(0)
  const autoExpandedOnce = useRef(false)
  // 编辑区首屏只渲染少数示范模块（root 子集）；用户点 root 的 +、展开全部、搜索定位或刷新时清除，
  // 回到全量模块视图。
  const [focusModules, setFocusModules] = useState<string[] | null>(null)
  const focusModulesRef = useRef<string[] | null>(null)
  focusModulesRef.current = focusModules

  // ── 小工具 ──
  const updateTree = useCallback((fn: (t: TreeState) => TreeState) => {
    const next = fn(treeRef.current)
    treeRef.current = next
    setTree(next)
  }, [])

  const showToast = useCallback((msg: string) => {
    setToast(msg)
    if (toastTimer.current) window.clearTimeout(toastTimer.current)
    toastTimer.current = window.setTimeout(() => setToast(null), 4500)
  }, [])

  const loadChildren = useCallback(
    (id: string): Promise<string[] | null> => {
      const cached = treeRef.current.children[id]
      if (cached) return Promise.resolve(cached)
      const inflight = pendingChildren.current[id]
      if (inflight) return inflight
      updateTree((t) => ({ ...t, loading: { ...t.loading, [id]: true } }))
      const p = (async (): Promise<string[] | null> => {
        try {
          const res = await pluginRequest<TreeChildrenOutput>('tree.children', { id })
          if (!res.ok) throw res.error
          if (!alive.current) return null
          updateTree((t) => {
            const nodes = { ...t.nodes }
            const parentOf = { ...t.parentOf }
            for (const c of res.children) {
              nodes[c.id] = c
              parentOf[c.id] = id
            }
            return {
              ...t,
              nodes,
              parentOf,
              children: { ...t.children, [id]: res.children.map((c) => c.id) },
              loading: { ...t.loading, [id]: false }
            }
          })
          return res.children.map((c) => c.id)
        } catch (err) {
          if (alive.current) {
            updateTree((t) => ({ ...t, loading: { ...t.loading, [id]: false } }))
            showToast(`加载子节点失败：${toErrorInfo(err).message}`)
          }
          return null
        } finally {
          delete pendingChildren.current[id]
        }
      })()
      pendingChildren.current[id] = p
      return p
    },
    [showToast, updateTree]
  )

  const requestFit = useCallback((target: FitTarget) => {
    pendingFit.current = target
  }, [])

  // ── 选择节点 + 详情 ──
  const selectNode = useCallback(
    (id: string) => {
      selectedRef.current = id
      setSelectedId(id)
      const cached = detailCache.current[id]
      if (cached) {
        setDetail(cached)
        setDetailError(null)
        setDetailLoading(false)
        return
      }
      setDetail(null)
      setDetailError(null)
      setDetailLoading(true)
      pluginRequest<DetailOutput>('node.detail', { id })
        .then((res) => {
          if (!alive.current) return
          if (res.ok) {
            detailCache.current[id] = res.detail
            if (selectedRef.current === id) {
              setDetail(res.detail)
              setDetailError(null)
            }
          } else if (selectedRef.current === id) {
            setDetailError(res.error)
          }
        })
        .catch((err) => {
          if (alive.current && selectedRef.current === id) setDetailError(errorFromUnknown(err))
        })
        .finally(() => {
          if (alive.current && selectedRef.current === id) setDetailLoading(false)
        })
    },
    []
  )

  const focusNode = useCallback(
    async (id: string) => {
      const node = treeRef.current.nodes[id]
      if (!node) return
      if (node.hasChildren && !treeRef.current.children[id]) {
        const kids = await loadChildren(id)
        if (!kids) return
      }
      updateTree((tr) => ({ ...tr, expanded: { ...tr.expanded, [id]: true } }))
      requestFit({ mode: 'node', id })
      selectNode(id)
    },
    [loadChildren, requestFit, selectNode, updateTree]
  )

  const toggleNode = useCallback(
    async (id: string) => {
      const t = treeRef.current
      // 首屏示范分支隔离时，点 root 的折叠按钮 = 恢复全部模块
      if (id === t.rootId && focusModulesRef.current) {
        setFocusModules(null)
        requestFit({ mode: 'all' })
        return
      }
      if (t.expanded[id]) {
        updateTree((tr) => {
          const expanded = { ...tr.expanded }
          delete expanded[id]
          return { ...tr, expanded }
        })
        // 收起会改变布局重心：把该节点重新居中，避免视口停留在空白区域
        requestFit({ mode: 'node', id })
        return
      }
      if (!t.children[id]) {
        const kids = await loadChildren(id)
        if (!kids) return
      }
      updateTree((tr) => ({ ...tr, expanded: { ...tr.expanded, [id]: true } }))
      // 展开后让被展开节点居中，子节点出现在其右侧
      requestFit({ mode: 'node', id })
    },
    [loadChildren, requestFit, updateTree]
  )

  const onSelectCard = useCallback(
    (id: string) => {
      selectNode(id)
    },
    [selectNode]
  )

  // ── 搜索定位：展开祖先 → 选中 → 居中 ──
  const locateHit = useCallback(
    async (hit: SearchHit) => {
      setSearchOpen(false)
      setQuery('')
      setSearchRes(null)
      // 命中不在首屏示范分支里时，先恢复全部模块，否则目标节点被隔离掉、无法定位
      if (focusModulesRef.current && hit.path.length > 0 && !focusModulesRef.current.includes(hit.path[0].id)) {
        setFocusModules(null)
      }
      for (const item of hit.path) {
        const known = treeRef.current.children[item.id]
        if (!known) await loadChildren(item.id)
        updateTree((tr) => ({ ...tr, expanded: { ...tr.expanded, [item.id]: true } }))
      }
      if (hit.nodeId !== 'root') {
        const parentId = hit.path.length > 0 ? hit.path[hit.path.length - 1].id : 'root'
        if (!treeRef.current.nodes[hit.nodeId] && treeRef.current.children[parentId]) {
          // 父节点已缓存但快照里没有目标（例如数据刷新）：强制重取一次
          updateTree((tr) => {
            const children = { ...tr.children }
            delete children[parentId]
            return { ...tr, children }
          })
          await loadChildren(parentId)
        }
      }
      requestFit({ mode: 'node', id: hit.nodeId })
      selectNode(hit.nodeId)
    },
    [loadChildren, requestFit, selectNode, updateTree]
  )

  // 展开任意节点的祖先路径并定位 + 选中（用于「关联需求」跳转、详情头栏定位按钮）。
  // 祖先路径优先从已知的 parentOf 链还原；节点尚未加载时向 worker 取一次 node.detail 拿到 path。
  // 折叠不可见的节点也能通过展开祖先链路重新显示（比 hit 跳转更稳）。
  const revealNodeById = useCallback(
    async (id: string) => {
      if (!id) return
      let path: PathItem[] = []
      if (treeRef.current.nodes[id]) {
        // 已知节点：从 parentOf 链还原祖先（不含自身）
        let cur = treeRef.current.parentOf[id]
        let guard = 0
        while (cur && guard++ < 32) {
          const n = treeRef.current.nodes[cur]
          path.unshift({ id: cur, label: n?.label ?? cur, kind: n?.kind ?? 'module' })
          cur = treeRef.current.parentOf[cur]
        }
      } else {
        // 未加载：向 worker 取一次详情拿完整祖先路径（path 不含自身）
        try {
          const res = await pluginRequest<DetailOutput>('node.detail', { id })
          if (res.ok) {
            path = res.detail.path
            detailCache.current[id] = res.detail
          }
        } catch {
          /* 取详情失败时退回空路径，仍尽量选中 */
        }
      }
      // 命中不在首屏示范分支里时，先恢复全部模块，否则目标被隔离掉、无法定位
      if (focusModulesRef.current && path.length > 0 && !focusModulesRef.current.includes(path[0].id)) {
        setFocusModules(null)
      }
      for (const item of path) {
        const known = treeRef.current.children[item.id]
        if (!known) await loadChildren(item.id)
        updateTree((tr) => ({ ...tr, expanded: { ...tr.expanded, [item.id]: true } }))
      }
      // 确保目标节点本身已加载在当前父节点的子集合里
      if (id !== 'root' && !treeRef.current.nodes[id]) {
        const parentId = path.length > 0 ? path[path.length - 1].id : treeRef.current.rootId
        if (parentId && treeRef.current.children[parentId]) {
          updateTree((tr) => {
            const children = { ...tr.children }
            delete children[parentId]
            return { ...tr, children }
          })
          await loadChildren(parentId)
        }
      }
      requestFit({ mode: 'node', id })
      selectNode(id)
    },
    [loadChildren, requestFit, selectNode, updateTree]
  )


  // 宽屏（编辑区）监听窗口宽度，切换卡片尺寸与留白
  useEffect(() => {
    if (typeof window === 'undefined') return
    const onResize = () => setWide(isEditorFrame() || window.innerWidth >= 1400)
    window.addEventListener('resize', onResize)
    return () => window.removeEventListener('resize', onResize)
  }, [])

  // 编辑区首屏「示范分支」：root 下只渲染少数几个模块，把其余模块收进 root 的「+N」折叠按钮。
  // 首屏目标是在 1440×900 下缩放到 60%+ 可读，一眼能读清「模块 → 子模块 → 需求页 → FR」：
  //   1. 按客户 taxonomy 顺序取前 FOCUS_MODULE_COUNT 个模块（用户心智顺序，不按节点数排序）；
  //   2. 在 modules 里挑示范分支：只要「真实需求页（kind=spec，跳过 reqgroup——分组下面还是 REQ
  //      列表，叶子更多、层级更深）」，且 FR 数 ≤ FOCUS_MAX_FRS（再多就只展开到需求页，不展开 FR）；
  //   3. 用与真实布局同规则的 estimateFitZoom 估算每个候选的缩放，取「缩放最高」的那个；
  //      并列时按 FR 数少的优先（稳定排序，保持 taxonomy 顺序）。
  // 收敛（2026-12-18）：这条启发式到此为止，不再继续调优；只保证首屏可读缩放 ≥ 0.6。
  // 子模块多的模块不会把根节点撑得太高，也就不会把整体缩放到不可读。
  // 数据分批到达会各触发一次重排，所以只在最后统一 fit 一次，避免中途出现卡片乱飞的中间态。
  // 侧栏窄屏不走这条路径，仍按 root + 全部模块看全局。
  const autoExpandWide = useCallback(
    async (rootId: string, rootChildren: NodeSummary[]) => {
      const gen = loadGen.current
      if (!rootChildren || rootChildren.length === 0) return
      const modules = [...rootChildren.filter((n) => n.hasChildren)]
      if (modules.length === 0) return
      const top = modules.slice(0, FOCUS_MODULE_COUNT).map((n) => n.id)
      const shownIds = new Set(top)
      const shown = modules.filter((n) => shownIds.has(n.id))
      setFocusModules(shown.map((n) => n.id))

      // 预加载需要估算的模块的子模块与需求页
      type Pick = { module: string; sub: string; spec: string; frCount: number }
      const candidates: Pick[] = []
      for (const mod of shown) {
        const subs = await loadChildren(mod.id)
        if (!alive.current || gen !== loadGen.current || !subs) continue
        for (const subId of subs) {
          const sub = treeRef.current.nodes[subId]
          if (!sub?.hasChildren) continue
          const specIds = await loadChildren(subId)
          if (!alive.current || gen !== loadGen.current || !specIds) continue
          for (const sid of specIds) {
            const spec = treeRef.current.nodes[sid]
            if (spec?.kind !== 'spec' || !spec.hasChildren) continue
            candidates.push({ module: mod.id, sub: subId, spec: sid, frCount: spec.childCount })
          }
        }
      }
      // 刷新已发生（代数变化）则放弃本次自动展开，保持干净的模块层概览
      if (!alive.current || gen !== loadGen.current) return
      // 需求页还没有任何数据时，也要让首屏展开到子模块层（不能直接 return 停在模块层）
      const baseExpanded: Record<string, boolean> = { ...treeRef.current.expanded }
      for (const mod of shown) baseExpanded[mod.id] = true
      if (candidates.length === 0) {
        updateTree((tree) => ({ ...tree, expanded: baseExpanded }))
        requestFit({ mode: 'all' })
        return
      }
      // 在估算里先把 FR ≤ FOCUS_MAX_FRS 的需求页子节点当作已加载（卡片高度按 kind 算，无需真实数据）
      const tr = treeRef.current
      const pane = document.querySelector('.react-flow') as HTMLElement | null
      const viewport = { width: pane?.clientWidth || window.innerWidth, height: pane?.clientHeight || window.innerHeight }
      const score = (p: Pick): number => {
        const expandFr = p.frCount <= FOCUS_MAX_FRS
        const children = expandFr
          ? { ...tr.children, [p.spec]: Array.from({ length: p.frCount }, (_, i) => `${p.spec}#_${i}`) }
          : tr.children
        const nodes: Record<string, NodeSummary> = { ...tr.nodes }
        if (expandFr) {
          // 估算只需要 kind 与 id；卡片高度只取决于 kind
          for (let i = 0; i < p.frCount; i++) nodes[`${p.spec}#_${i}`] = { ...(tr.nodes[p.spec] as NodeSummary), id: `${p.spec}#_${i}`, kind: 'fr', hasChildren: false }
        }
        return estimateFitZoom({
          rootId: rootId,
          nodes,
          children,
          expanded: { ...tr.expanded, [p.module]: true, [p.sub]: true, [p.spec]: expandFr },
          rootShown: shownIds,
          scale: WIDE_SCALE,
          viewport,
          minZoom: 0.55,
          pad: 0.08,
          extraHeight: (s) => extraBadgeRowsHeight(s, WIDE_SCALE)
        })
      }
      // 稳定排序：估算缩放降序 → FR 数少的优先
      const ranked = candidates
        .map((p, i) => ({ p, i, z: score(p) }))
        .sort(
          (a, b) =>
            b.z - a.z ||
            a.p.frCount - b.p.frCount ||
            a.i - b.i
        )
      const best = ranked[0].p
      const expandFr = best.frCount <= FOCUS_MAX_FRS
      // 1) 先把示范分支搭起来：模块 → 子模块（→ 需求页 → FR）。起始层级至少到子模块。
      const focusExpanded: Record<string, boolean> = { ...tr.expanded }
      focusExpanded[best.module] = true
      focusExpanded[best.sub] = true
      if (expandFr) focusExpanded[best.spec] = true
      // 2) 起始层级加深到子模块：在不把首屏缩得太小的前提下，把其它首屏模块也展开到子模块层。
      const zoomOf = (expanded: Record<string, boolean>): number =>
        estimateFitZoom({
          rootId,
          nodes: tr.nodes,
          children: tr.children,
          expanded,
          rootShown: shownIds,
          scale: WIDE_SCALE,
          viewport,
          minZoom: 0.55,
          pad: 0.09,
          extraHeight: (s) => extraBadgeRowsHeight(s, WIDE_SCALE)
        })
      for (const mod of shown) {
        if (mod.id === best.module) continue
        const trial = { ...focusExpanded, [mod.id]: true }
        if (zoomOf(trial) >= 0.6) focusExpanded[mod.id] = true
      }
      updateTree((tree) => ({ ...tree, expanded: focusExpanded }))
      if (expandFr) {
        await loadChildren(best.spec)
        if (!alive.current || gen !== loadGen.current) return
      }
      requestFit({ mode: 'all' })
    },
    [loadChildren, requestFit, updateTree]
  )

  const autoExpandWideRef = useRef<typeof autoExpandWide | null>(null)
  autoExpandWideRef.current = autoExpandWide

  // 侧栏（窄屏）首屏默认展开到子模块层：root → 模块 → 子模块。
  // 保持「点击卡片才展开下一层」：只多展开一层，不展开需求页 / FR。
  // 15 个模块 + 55 个子模块全展开时 fit 缩放只有 ~10%（缩成一团），因此按子模块数量从小到大
  // 依次展开模块，在保持可读缩放（≥ SIDEBAR_MIN_FIT_ZOOM）的同时至少展开
  // SIDEBAR_MIN_EXPANDED_MODULES 个模块；其余模块保持收起但仍在首屏可见，用户可随时点 + 展开。
  const autoExpandSidebar = useCallback(
    async (rootId: string, rootChildren: NodeSummary[]) => {
      const gen = loadGen.current
      if (!rootChildren || rootChildren.length === 0) return
      const modules = rootChildren.filter((n) => n.hasChildren)
      if (modules.length === 0) return
      // 懒加载所有模块的子模块（只展开到子模块层，不再往下）
      for (const mod of modules) {
        if (!alive.current || gen !== loadGen.current) return
        await loadChildren(mod.id)
      }
      if (!alive.current || gen !== loadGen.current) return
      const tr = treeRef.current
      const pane = document.querySelector('.react-flow') as HTMLElement | null
      const viewport = { width: pane?.clientWidth || window.innerWidth, height: pane?.clientHeight || window.innerHeight }
      const allIds = new Set(modules.map((n) => n.id))
      const zoomOf = (expanded: Record<string, boolean>): number =>
        estimateFitZoom({
          rootId,
          nodes: tr.nodes,
          children: tr.children,
          expanded,
          rootShown: allIds,
          scale: 1,
          viewport,
          minZoom: 0.08,
          pad: 0.14,
          extraHeight: (s) => extraBadgeRowsHeight(s, 1)
        })
      const expanded: Record<string, boolean> = { ...tr.expanded, [rootId]: true }
      // 子模块少的模块优先（对整体缩放影响最小），逐个尝试展开到子模块层
      const bySize = [...modules].sort((a, b) => a.childCount - b.childCount)
      let expandedCount = 0
      for (const mod of bySize) {
        const trial = { ...expanded, [mod.id]: true }
        const z = zoomOf(trial)
        if (expandedCount < SIDEBAR_MIN_EXPANDED_MODULES || z >= SIDEBAR_MIN_FIT_ZOOM) {
          expanded[mod.id] = true
          expandedCount += 1
        }
      }
      updateTree((tree) => ({ ...tree, expanded }))
      requestFit({ mode: 'all' })
    },
    [loadChildren, requestFit, updateTree]
  )

  const autoExpandSidebarRef = useRef<typeof autoExpandSidebar | null>(null)
  autoExpandSidebarRef.current = autoExpandSidebar

  // 在编辑区打开（全宽）：向 worker 请求写占位并 editor.open
  const openInEditorTab = useCallback(async () => {
    if (openState === 'busy') return
    setOpenState('busy')
    try {
      const res = await pluginRequest<OpenEditorOutput>('open.editor', {})
      if (res.ok) {
        showToast(`已在编辑区打开：${res.workspacePath}/${res.relativePath}`)
      } else {
        showToast(`无法在编辑区打开：${res.error.message}`)
      }
    } catch (err) {
      showToast(`无法在编辑区打开：${errorFromUnknown(err).message}`)
    } finally {
      setOpenState('idle')
    }
  }, [openState, showToast])

  // ── 首屏加载 ──
  // autoExpand=true 用于首次进入（面板首次打开 / 编辑区首次挂载）：保持上一轮的默认自动展开
  // （侧栏到子模块层、编辑区示范分支）。点击「刷新」或错误重试时传 false，只回到干净的初始概览：
  // root + 全部模块层（模块自身收起），不调用 autoExpandWide / autoExpandSidebar。
  const loadInitial = useCallback(
    async (refresh: boolean, autoExpand = true) => {
      const gen = ++loadGen.current
      setBooting(true)
      setError(null)
      setDetail(null)
      setDetailError(null)
      selectedRef.current = null
      setSelectedId(null)
      detailCache.current = {}
      pendingChildren.current = {}
      autoExpandedOnce.current = false
      setFocusModules(null)
      try {
        const [statsRes, rootRes] = await Promise.all([
          pluginRequest<StatsOutput>('stats', refresh ? { refresh: true } : undefined),
          pluginRequest<TreeRootOutput>('tree.root')
        ])
        if (!alive.current) return
        if (!statsRes.ok) throw statsRes.error
        if (!rootRes.ok) throw rootRes.error
        setStats(statsRes)
        const nodes: Record<string, NodeSummary> = { [rootRes.root.id]: rootRes.root }
        const parentOf: Record<string, string> = {}
        for (const c of rootRes.children) {
          nodes[c.id] = c
          parentOf[c.id] = rootRes.root.id
        }
        const base: TreeState = {
          rootId: rootRes.root.id,
          nodes,
          parentOf,
          children: { [rootRes.root.id]: rootRes.children.map((c) => c.id) },
          expanded: { [rootRes.root.id]: true },
          loading: {}
        }
        treeRef.current = base
        setTree(base)
        setBooting(false)
        requestFit({ mode: 'all' })

        if (!autoExpand) return

        // 首次自动展开：宽屏（编辑区）展开到示范分支的 FR；窄屏（侧栏）默认展开到子模块层
        // （root → 模块 → 子模块），让一打开就能看到模块 / 子模块结构。用 ref 读取：侧栏面板打开后
        // 用户点「在编辑区打开」时不会重新挂载。刷新（autoExpand=false）时跳过，避免再次铺开卡片/资产。
        autoExpandedOnce.current = true
        if (wideRef.current) void autoExpandWideRef.current?.(rootRes.root.id, rootRes.children)
        else void autoExpandSidebarRef.current?.(rootRes.root.id, rootRes.children)
      } catch (err) {
        if (!alive.current) return
        setError(toErrorInfo(err))
        setBooting(false)
      }
    },
    [loadChildren, requestFit, updateTree]
  )

  useEffect(() => {
    alive.current = true
    void loadInitial(false)
    const unsub = subscribeTheme((t) => {
      setTheme(t)
      applyTheme(t)
    })
    startDocumentHandshake()
    return () => {
      alive.current = false
      unsub()
      if (toastTimer.current) window.clearTimeout(toastTimer.current)
      if (fitTimer.current) window.clearTimeout(fitTimer.current)
    }
  }, [loadInitial])

  // 全体展开 / 收起
  const expandAll = useCallback(async () => {
    // 展开 root 及所有已加载的 module / submodule / spec（懒加载它们的直接子节点）
    const expandLevels = async () => {
      const ids = new Set<string>(['root'])
      for (const c of Object.values(treeRef.current.nodes)) {
        if (c.kind === 'module' || c.kind === 'submodule' || c.kind === 'spec') ids.add(c.id)
      }
      for (const id of ids) {
        if (alive.current) await loadChildren(id)
        updateTree((tr) => ({ ...tr, expanded: { ...tr.expanded, [id]: true } }))
      }
    }
    setTips(true)
    setFocusModules(null)
    await expandLevels()
    requestFit({ mode: 'all' })
  }, [loadChildren, requestFit, updateTree])

  const collapseAll = useCallback(() => {
    setFocusModules(null)
    updateTree((tr) => ({ ...tr, expanded: tr.rootId ? { [tr.rootId]: true } : {} }))
    requestFit({ mode: 'all' })
  }, [requestFit, updateTree])

  // ── 搜索（防抖 180ms） ──
  useEffect(() => {
    const raw = query.trim()
    if (!raw) {
      setSearchRes(null)
      setSearchError(null)
      setSearchLoading(false)
      return
    }
    setSearchOpen(true)
    setSearchLoading(true)
    const seq = ++searchSeq.current
    const timer = window.setTimeout(() => {
      pluginRequest<SearchOutput>('search', { q: raw, limit: 30 })
        .then((res) => {
          if (!alive.current || seq !== searchSeq.current) return
          if (res.ok) {
            setSearchRes(res)
            setSearchError(null)
            setActiveHit(0)
          } else {
            setSearchRes(null)
            setSearchError(res.error)
          }
        })
        .catch((err) => {
          if (!alive.current || seq !== searchSeq.current) return
          setSearchRes(null)
          setSearchError(errorFromUnknown(err))
        })
        .finally(() => {
          if (alive.current && seq === searchSeq.current) setSearchLoading(false)
        })
    }, 180)
    return () => window.clearTimeout(timer)
  }, [query])

  // ── 布局计算 ──
  const moduleIds = useMemo(
    () => (tree.children[tree.rootId ?? ''] ?? []).filter((id) => id.startsWith('icc/')),
    [tree.children, tree.rootId]
  )
  const moduleColors = useMemo(() => buildModuleColors(moduleIds), [moduleIds])

  const pathIds = useMemo(() => {
    const set = new Set<string>()
    if (!selectedId) return set
    let cur: string | undefined = selectedId
    let guard = 0
    while (cur && guard++ < 32) {
      set.add(cur)
      cur = tree.parentOf[cur]
    }
    if (detail && detail.id === selectedId) {
      for (const p of detail.path) set.add(p.id)
    }
    return set
  }, [selectedId, tree.parentOf, detail])

  const extraHeight = useMemo(
    () => (s: NodeSummary) => extraBadgeRowsHeight(s, wide ? WIDE_SCALE : 1),
    [wide]
  )

  const { nodes: flowNodes, edges: flowEdges } = useMemo(
    () =>
      computeFlow({
        rootId: tree.rootId,
        nodes: tree.nodes,
        children: tree.children,
        expanded: tree.expanded,
        loading: tree.loading,
        selectedId,
        pathIds,
        moduleColors,
        lens,
        rootChildrenFilter: focusModules,
        focusHint: focusModules ? `首屏聚焦 ${focusModules.length} 个模块 · 点 − 显示全部 ${moduleIds.length} 个` : null,
        scale: wide ? WIDE_SCALE : 1,
        extraHeight,
        onToggle: (id) => void toggleNode(id),
        onSelect: onSelectCard,
        onFocus: (id) => void focusNode(id)
      }),
    [tree, selectedId, pathIds, moduleColors, lens, wide, focusModules, extraHeight, toggleNode, onSelectCard, focusNode]
  )

  // 按布局坐标手动换算「铺满」视口：React Flow 的 fitView 依赖节点测量，首屏懒加载/分批到达时
  // 常把还没测量的节点算成 0 尺寸，导致缩放忽大忽小甚至糊成一团。这里直接用布局坐标算边界。
  const fitAllNodes = useCallback(() => {
    const pane = document.querySelector('.react-flow') as HTMLElement | null
    if (!pane) return
    const rect = pane.getBoundingClientRect()
    const list = flowNodesRef.current
    if (rect.width < 40 || rect.height < 40 || list.length === 0) return
    let minX = Infinity
    let minY = Infinity
    let maxX = -Infinity
    let maxY = -Infinity
    for (const n of list) {
      const w = typeof n.width === 'number' ? n.width : nodeSize(n.data.summary.kind, n.data.cardScale ?? 1).w
      const h = typeof n.height === 'number' ? n.height : nodeSize(n.data.summary.kind, n.data.cardScale ?? 1).h + (n.data.heightBonus ?? 0)
      minX = Math.min(minX, n.position.x)
      minY = Math.min(minY, n.position.y)
      maxX = Math.max(maxX, n.position.x + w)
      maxY = Math.max(maxY, n.position.y + h)
    }
    const pad = wide ? 0.09 : 0.14
    const bw = Math.max(1, maxX - minX)
    const bh = Math.max(1, maxY - minY)
    // 宽屏编辑区：缩放夹在 [0.55, 0.95]（放得下时最多适配到 95%，放不下时不缩到 55% 以下糊成一团）
    const zoom = Math.max(wide ? 0.55 : 0.12, Math.min(0.95, Math.min((rect.width * (1 - pad * 2)) / bw, (rect.height * (1 - pad * 2)) / bh)))
    const cx = (minX + maxX) / 2
    const cy = (minY + maxY) / 2
    void rf.setViewport(
      { x: rect.width / 2 - cx * zoom, y: rect.height / 2 - cy * zoom, zoom },
      { duration: 420 }
    )
  }, [rf, wide])

  // 节点变化后执行挂起的视角调整
  const flowNodesRef = useRef<MindFlowNode[]>([])
  flowNodesRef.current = flowNodes
  useEffect(() => {
    const target = pendingFit.current
    if (!target || flowNodes.length === 0) return
    pendingFit.current = null
    if (fitTimer.current) window.clearTimeout(fitTimer.current)
    fitTimer.current = window.setTimeout(() => {
      fitTimer.current = null
      try {
        if (target.mode === 'all') {
          fitAllNodes()
        } else {
          // 目标节点可能因为 onlyRenderVisibleElements 尚未测量/挂载，直接按布局坐标居中更可靠
          const n = flowNodesRef.current.find((x) => x.id === target.id)
          if (!n) return
          const w = typeof n.width === 'number' ? n.width : nodeSize(n.data.summary.kind, n.data.cardScale ?? 1).w
          const h = typeof n.height === 'number' ? n.height : nodeSize(n.data.summary.kind, n.data.cardScale ?? 1).h + (n.data.heightBonus ?? 0)
          void rf.setCenter(n.position.x + w / 2, n.position.y + h / 2, {
            zoom: wide ? 0.86 : 0.72,
            duration: 420
          })
        }
      } catch {
        /* ignore */
      }
    }, 60)
  }, [flowNodes, rf, wide, fitAllNodes])

  useOnViewportChange({
    onChange: (v) => {
      const z = Math.round(v.zoom * 100)
      setZoom((prev) => (prev === z ? prev : z))
    }
  })

  // 键盘快捷键：/
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null
      const typing = target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA')
      if (e.key === '/' && !typing) {
        e.preventDefault()
        searchInputRef.current?.focus()
      }
      if (e.key === 'Escape') {
        if (typing) (target as HTMLInputElement).blur()
        setSearchOpen(false)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  const onSearchKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Escape') {
      setSearchOpen(false)
      ;(e.target as HTMLInputElement).blur()
      return
    }
    const hits = searchRes?.hits ?? []
    if (e.key === 'ArrowDown' && hits.length > 0) {
      e.preventDefault()
      setActiveHit((i) => (i + 1) % hits.length)
    } else if (e.key === 'ArrowUp' && hits.length > 0) {
      e.preventDefault()
      setActiveHit((i) => (i - 1 + hits.length) % hits.length)
    } else if (e.key === 'Enter') {
      const hit = hits[activeHit]
      if (hit) {
        e.preventDefault()
        void locateHit(hit)
      }
    }
  }

  const onThemeToggle = () => {
    const next: 'dark' | 'light' = theme === 'dark' ? 'light' : 'dark'
    setTheme(next)
    applyTheme(next)
  }

  const selectedSummary = selectedId ? tree.nodes[selectedId] : null
  const hasTree = Boolean(tree.rootId)
  const isEmpty = hasTree && (tree.nodes[tree.rootId!]?.childCount ?? 0) === 0 && !booting

  return (
    <div className={`mm-app${editorMode ? ' mm-editor' : ' mm-sidebar'}${wide ? ' mm-wide' : ''}`}>
      <header className="mm-topbar">
        <div className="mm-title-wrap">
          <span className="mm-logo" aria-hidden>
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none">
              <circle cx="5" cy="12" r="3" fill="currentColor" />
              <circle cx="19" cy="6" r="2.4" fill="currentColor" opacity="0.85" />
              <circle cx="19" cy="12" r="2.4" fill="currentColor" opacity="0.85" />
              <circle cx="19" cy="18" r="2.4" fill="currentColor" opacity="0.85" />
              <path d="M8 12h3m0 0 5.2-5.4M11 12l5.2 0M11 12l5.2 5.4" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" />
            </svg>
          </span>
          <div>
            <div className="mm-title">需求用例导图</div>
            <div className="mm-subtitle">
              {stats ? (
                <>
                  {stats.db.driver} · {fmtBytes(stats.db.sizeBytes)} · 加载 {stats.db.loadMs}ms
                  {stats.db.snapshot ? ' · 临时快照' : ' · 只读'}
                </>
              ) : (
                '只读 workbench.db'
              )}
            </div>
          </div>
        </div>

        <div className="mm-chips" aria-label="统计概览">
          {stats ? (
            <>
              <span className="mm-chip chip-accent" title="需求页（SPEC）">
                <b>SPEC</b> {fmtNum(stats.counts.specs)}
              </span>
              <span className="mm-chip" title="功能需求（FR）">
                <b>FR</b> {fmtNum(stats.counts.frs)}
              </span>
              <span className="mm-chip chip-info" title="验收标准（AC）">
                <b>AC</b> {fmtNum(stats.counts.acs)}
              </span>
              <span className="mm-chip chip-violet" title="独立需求（REQ）">
                <b>REQ</b> {fmtNum(stats.counts.reqs)}
              </span>
              <span className="mm-chip chip-success" title="测试用例">
                <b>用例</b> {fmtNum(stats.counts.testcases)}
              </span>
              <span className="mm-chip" title="测试点">
                <b>测试点</b> {fmtNum(stats.counts.testpoints)}
              </span>
              <span
                className="mm-chip chip-coverage"
                title={`AC 覆盖：${stats.coverage.acWithCasesOrTp}/${stats.coverage.acTotal}（有用例 ${stats.coverage.acWithCases}，仅测试点 ${stats.coverage.acWithTestpoints}）`}
              >
                <b>AC覆盖</b> {stats.coverage.acCoveredPct}%
              </span>
            </>
          ) : (
            <span className="mm-chip mm-chip-skeleton">加载统计…</span>
          )}
        </div>

        <div className="mm-search-wrap">
          <span className="mm-search-icon" aria-hidden>
            ⌕
          </span>
          <input
            ref={searchInputRef}
            className="mm-search-input"
            type="search"
            placeholder="搜索 SPEC / FR / AC / REQ / 用例…"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onFocus={() => {
              if (query.trim()) setSearchOpen(true)
            }}
            onKeyDown={onSearchKeyDown}
            aria-label="搜索需求、验收标准与用例"
          />
          {query && (
            <button
              type="button"
              className="mm-search-clear"
              onClick={() => {
                setQuery('')
                searchInputRef.current?.focus()
              }}
              aria-label="清空搜索"
            >
              ×
            </button>
          )}

          {searchOpen && query.trim().length > 0 && (
            <div className="mm-search-pop" role="listbox">
              <div className="mm-search-meta">
                {searchLoading ? (
                  <span>
                    <span className="mm-spinner mm-spinner-xs" /> 搜索中…
                  </span>
                ) : searchError ? (
                  <span className="mm-err-inline">搜索失败：{searchError.message}</span>
                ) : searchRes ? (
                  <span>
                    共 <b>{searchRes.total}</b> 条命中 · 展示 {searchRes.hits.length} 条 · {searchRes.tookMs}ms
                  </span>
                ) : null}
              </div>
              <div className="mm-search-list">
                {!searchLoading && !searchError && searchRes && searchRes.hits.length === 0 && (
                  <div className="mm-search-empty">没有找到匹配「{searchRes.q}」的节点</div>
                )}
                {searchRes?.hits.map((hit, idx) => (
                  <button
                    type="button"
                    key={hit.nodeId}
                    className={`mm-hit${idx === activeHit ? ' is-active' : ''}`}
                    onMouseEnter={() => setActiveHit(idx)}
                    onClick={() => void locateHit(hit)}
                    data-hit-id={hit.nodeId}
                    role="option"
                    aria-selected={idx === activeHit}
                  >
                    <div className="mm-hit-top">
                      <span className={`mm-kind-tag kind-${hit.kind}`}>{KIND_LABEL[hit.kind]}</span>
                      {hit.code && <span className="mm-hit-code">{hit.code}</span>}
                    </div>
                    <div className="mm-hit-label">{hit.label}</div>
                    <div className="mm-hit-snippet">{hit.snippet}</div>
                    {hit.path.length > 0 && (
                      <div className="mm-hit-path">
                        {hit.path.map((p) => p.label).join(' › ')}
                      </div>
                    )}
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>
      </header>

      <div className="mm-toolbar">
        <div className="mm-tool-group">
          <button type="button" className="mm-btn" onClick={() => void expandAll()} title="展开模块、子模块与需求页的下一层">
            展开
          </button>
          <button type="button" className="mm-btn" onClick={collapseAll} title="收起到根节点">
            收起
          </button>
          <button
            type="button"
            className="mm-btn"
            onClick={fitAllNodes}
            title="适应画布"
          >
            Fit
          </button>
        </div>

        <div className="mm-tool-group mm-zoom-group">
          <button
            type="button"
            className="mm-btn mm-btn-icon"
            onClick={() => void rf.zoomOut({ duration: 160 })}
            title="缩小"
            aria-label="缩小"
          >
            −
          </button>
          <span className="mm-zoom-val" title="当前缩放比例">
            {zoom}%
          </span>
          <button
            type="button"
            className="mm-btn mm-btn-icon"
            onClick={() => void rf.zoomIn({ duration: 160 })}
            title="放大"
            aria-label="放大"
          >
            +
          </button>
        </div>

        <div className="mm-tool-group mm-lens-group" role="group" aria-label="视角筛选">
          <span className="mm-tool-label">视角</span>
          {(
            [
              ['all', '全部'],
              ['cases', '有用例'],
              ['gaps', '未覆盖']
            ] as [Lens, string][]
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              className={`mm-seg${lens === key ? ' is-active' : ''}`}
              onClick={() => setLens(key)}
              title={
                key === 'all'
                  ? '显示全部节点'
                  : key === 'cases'
                    ? '压暗没有用例的子树'
                    : '只保留未覆盖的 AC 及其祖先路径'
              }
            >
              {label}
            </button>
          ))}
        </div>

        <div className="mm-tool-spacer" />

        <div className="mm-tool-group">
          <span className="mm-db-badge" title={stats?.db.path ?? ''}>
            {stats?.db.taxonomyLoaded ? 'taxonomy 已加载' : 'taxonomy 未加载'} ·{' '}
            {stats ? fmtTime(stats.db.mtimeMs) : '-'}
          </span>
          <button
            type="button"
            className="mm-btn"
            onClick={() => void loadInitial(true, false)}
            title="重新读取数据库与 taxonomy（回到干净的模块层概览）"
          >
            刷新
          </button>
          <button
            type="button"
            className="mm-btn"
            onClick={onThemeToggle}
            title={theme === 'dark' ? '切换到亮色主题' : '切换到暗色主题'}
          >
            {theme === 'dark' ? '☾ 暗色' : '☀ 亮色'}
          </button>
          {editorMode ? (
            <span className="mm-mode-badge" title="当前在编辑区标签页（全宽）中打开">
              ⤢ 全宽模式
            </span>
          ) : (
            <button
              type="button"
              className="mm-btn mm-btn-open-editor"
              onClick={() => void openInEditorTab()}
              disabled={openState === 'busy'}
              title="在编辑区标签页（全宽）中打开需求用例导图，获得大屏画布"
              data-action="open-editor"
            >
              {openState === 'busy' ? '打开中…' : '在编辑区打开 ⤢'}
            </button>
          )}
        </div>
      </div>

      <div className="mm-body">
        <div className="mm-canvas">
          {error ? (
            <div className="mm-state mm-state-error" role="alert">
              <div className="mm-state-icon">!</div>
              <div className="mm-state-title">无法读取需求数据</div>
              <div className="mm-state-msg">{error.message}</div>
              <div className="mm-state-meta">
                <span>错误码：{error.code}</span>
                {error.dbPath && <span>数据库：{error.dbPath}</span>}
                {error.detail && <span>详情：{error.detail}</span>}
              </div>
              <button type="button" className="mm-btn mm-btn-primary" onClick={() => void loadInitial(true, false)}>
                重试
              </button>
            </div>
          ) : isEmpty ? (
            <div className="mm-state">
              <div className="mm-state-title">数据库里还没有需求导图数据</div>
              <div className="mm-state-msg">请检查 workbench.db 是否包含 items（reqSpecs / requirements）、hierarchy、testcase 等表。</div>
            </div>
          ) : (
            <ReactFlow
              nodes={flowNodes}
              edges={flowEdges}
              nodeTypes={nodeTypes}
              onlyRenderVisibleElements
              fitView
              fitViewOptions={{ padding: wide ? 0.1 : 0.16, maxZoom: 0.95 }}
              minZoom={0.08}
              maxZoom={1.9}
              nodesDraggable={false}
              nodesConnectable={false}
              elementsSelectable={false}
              panOnScroll
              zoomOnDoubleClick={false}
              selectionOnDrag={false}
              proOptions={{ hideAttribution: true }}
              onPaneClick={() => {
                setTips(false)
                setSearchOpen(false)
              }}
              className={`mm-flow mm-theme-${theme}`}
            >
              <Background variant={BackgroundVariant.Dots} gap={22} size={1.2} color="var(--mm-dot-bg)" />
              {/* 画布右下角的可见开关：按钮带文字标签 + 选中高亮，替代只有图标、看不出用途的默认控件 */}
              <FlowPanel position="bottom-left" className="mm-canvas-ctls">
                <button
                  type="button"
                  className={`mm-canvas-ctl${mapCtlOn ? ' is-on' : ''}`}
                  aria-pressed={mapCtlOn}
                  onClick={() => setMapCtlOn((v) => !v)}
                  title={mapCtlOn ? '隐藏画布缩放按钮（− / 百分比 / +）' : '显示画布缩放按钮'}
                >
                  <span className="mm-canvas-ctl-ico" aria-hidden="true">{mapCtlOn ? '⊟' : '⊞'}</span>
                  <span>缩放按钮</span>
                </button>
                <button
                  type="button"
                  className={`mm-canvas-ctl${miniMapOn ? ' is-on' : ''}`}
                  aria-pressed={miniMapOn}
                  onClick={() => setMiniMapOn((v) => !v)}
                  title={miniMapOn ? '隐藏右下角导图缩略图' : '显示右下角导图缩略图'}
                >
                  <span className="mm-canvas-ctl-ico" aria-hidden="true">{miniMapOn ? '▦' : '▢'}</span>
                  <span>缩略图</span>
                </button>
              </FlowPanel>
              {mapCtlOn && (
                <FlowPanel position="bottom-left" className="mm-zoom-panel">
                  <button
                    type="button"
                    className="mm-zoom-btn"
                    onClick={() => void rf.zoomOut({ duration: 160 })}
                    title="缩小画布"
                    aria-label="缩小画布"
                  >
                    −
                  </button>
                  <span className="mm-zoom-panel-val" title="当前缩放比例">
                    {zoom}%
                  </span>
                  <button
                    type="button"
                    className="mm-zoom-btn"
                    onClick={() => void rf.zoomIn({ duration: 160 })}
                    title="放大画布"
                    aria-label="放大画布"
                  >
                    +
                  </button>
                  <button
                    type="button"
                    className="mm-zoom-btn mm-zoom-fit"
                    onClick={fitAllNodes}
                    title="适应画布：把所有节点缩放到可见范围"
                  >
                    适应
                  </button>
                </FlowPanel>
              )}
              {miniMapOn && (
                <MiniMap
                  position="bottom-right"
                  pannable
                  zoomable
                  nodeColor={(n) => `${(n.data as { color?: string } | undefined)?.color ?? '#64748b'}cc`}
                  nodeStrokeWidth={0}
                  maskColor="var(--mm-minimap-mask)"
                  ariaLabel="导图缩略图"
                />
              )}
              {tips && (
                <div className="mm-canvas-tip">
                  已展开所有模块 / 子模块 / 需求页的下一层；继续点击卡片上的 + 可展开 FR → AC → 用例。
                </div>
              )}
            </ReactFlow>
          )}

          {booting && !error && (
            <div className="mm-boot-overlay">
              <span className="mm-spinner" />
              <span>正在只读加载 workbench.db…</span>
            </div>
          )}

          {toast && (
            <div className="mm-toast" role="status">
              {toast}
            </div>
          )}
        </div>

        {selectedId && (
          <aside className="mm-drawer is-open" aria-label="节点详情">
            <>
              <div className="mm-drawer-head">
                <div className="mm-drawer-head-top">
                  <span className={`mm-kind-tag kind-${selectedSummary?.kind ?? detail?.kind ?? 'spec'}`}>
                    {selectedSummary ? KIND_LABEL[selectedSummary.kind] : detail ? KIND_LABEL[detail.kind] : '节点'}
                  </span>
                  {selectedSummary?.code && <span className="mm-drawer-code">{selectedSummary.code}</span>}
                  <span className="mm-spacer" />
                  <button
                    type="button"
                    className="mm-icon-btn mm-locate-node"
                    onClick={() => {
                      if (selectedId) void revealNodeById(selectedId)
                    }}
                    aria-label="定位到节点"
                    title="定位到节点：在画布中居中并高亮当前节点"
                  >
                    <span aria-hidden="true">⌖</span>
                    <span className="mm-icon-btn-label">定位</span>
                  </button>
                  <button
                    type="button"
                    className="mm-icon-btn mm-close-detail"
                    onClick={() => {
                      selectedRef.current = null
                      setSelectedId(null)
                      setDetail(null)
                      setDetailError(null)
                    }}
                    aria-label="关闭详情"
                    title="关闭详情"
                  >
                    <span aria-hidden="true">×</span>
                    <span className="mm-icon-btn-label">关闭详情</span>
                  </button>
                </div>
                <div className="mm-drawer-title">{detail ? detailTitle(detail) : selectedSummary?.label ?? selectedId}</div>
              </div>
              <div className="mm-drawer-body">
                {detailLoading && (
                  <div className="mm-drawer-loading">
                    <span className="mm-spinner" />
                    <span>加载详情…</span>
                  </div>
                )}
                {detailError && (
                  <div className="mm-err-box">
                    <div className="mm-err-title">详情加载失败（{detailError.code}）</div>
                    <div className="mm-err-msg">{detailError.message}</div>
                    <button type="button" className="mm-btn" onClick={() => selectedId && selectNode(selectedId)}>
                      重试
                    </button>
                  </div>
                )}
                {!detailLoading && detail && (
                  <DetailBody
                    detail={detail}
                    onSelectId={(id) => void revealNodeById(id)}
                  />
                )}
              </div>
            </>
            </aside>
          )}
      </div>
    </div>
  )
}

function detailTitle(detail: Detail): string {
  if ('title' in detail && detail.title) return detail.title
  if (detail.kind === 'tp') return detail.tpId
  return detail.id
}

// ── 详情渲染 ────────────────────────────────────────────────────────────────

function Section({ title, extra, children }: { title: string; extra?: React.ReactNode; children: React.ReactNode }) {
  return (
    <section className="mm-sec">
      <div className="mm-sec-head">
        <h3>{title}</h3>
        {extra && <span className="mm-sec-extra">{extra}</span>}
      </div>
      {children}
    </section>
  )
}

function TextBlock({ text, mono }: { text: string; mono?: boolean }) {
  if (!text) return <span className="mm-muted">—</span>
  return <div className={`mm-text${mono ? ' mm-mono' : ''}`}>{text}</div>
}

function Tag({ tone, children, title }: { tone?: string; children: React.ReactNode; title?: string }) {
  return (
    <span className={`mm-badge tone-${tone ?? 'neutral'}`} title={title}>
      {children}
    </span>
  )
}

function PathTrail({ path }: { path: { id: string; label: string; kind: NodeKind }[] }) {
  if (!path.length) return null
  return (
    <div className="mm-path-trail">
      {path.map((p) => (
        <span key={p.id} className={`mm-path-item kind-${p.kind}`}>
          {p.label}
        </span>
      ))}
      <span className="mm-path-self">当前</span>
    </div>
  )
}

function SnapshotGrid({ snap }: { snap: import('../protocol.ts').StatsSnapshot }) {
  const items: [string, number | string][] = [
    ['SPEC', snap.specs],
    ['FR', snap.frs],
    ['AC', snap.acs],
    ['REQ', snap.reqs],
    ['用例', snap.cases],
    ['测试点', snap.testpoints],
    ['必须 AC', snap.mustAc],
    ['必须 AC 已覆盖', `${snap.mustCovered}/${snap.mustAc}`],
    ['业务规则 BR', snap.brs],
    ['延后 AC', snap.deferredAc]
  ]
  return (
    <div className="mm-stat-grid">
      {items.map(([k, v]) => (
        <div key={k} className="mm-stat-cell">
          <b>{typeof v === 'number' ? fmtNum(v) : v}</b>
          <span>{k}</span>
        </div>
      ))}
    </div>
  )
}

function DeviceStatRow({ label, stats }: { label: string; stats: { key: string; count: number }[] }) {
  if (!stats.length) return null
  return (
    <div className="mm-dstat-row">
      <span className="mm-dstat-label">{label}</span>
      <div className="mm-dstat-values">
        {stats.map((s) => (
          <span key={s.key} className="mm-dstat">
            {s.key} <b>{s.count}</b>
          </span>
        ))}
      </div>
    </div>
  )
}

function TcList({ items }: { items: import('../protocol.ts').TcSummary[] }) {
  if (!items.length) return <div className="mm-muted">暂无关联用例</div>
  return (
    <div className="mm-list">
      {items.map((tc) => (
        <div key={tc.caseId} className="mm-list-row mm-tc-row">
          <div className="mm-list-row-top">
            <span className="mm-mono mm-list-code">{tc.caseId}</span>
            <Tag tone={prioTone(tc.priority)}>{tc.priority || '-'}</Tag>
            <Tag tone={tc.executionMode === '自动化' ? 'auto' : tc.executionMode === '手动' ? 'manual' : 'semi'}>
              {tc.executionMode || '未标注'}
            </Tag>
            <Tag tone={tc.status === 'draft' ? 'draft' : tc.status === 'executed' ? 'success' : 'neutral'}>
              {tc.status || '-'}
            </Tag>
          </div>
          <div className="mm-list-label">{tc.title}</div>
          {tc.testPoint && <div className="mm-list-sub">测试点：{tc.testPoint}</div>}
        </div>
      ))}
    </div>
  )
}

function DetailBody({ detail, onSelectId }: { detail: Detail; onSelectId: (id: string) => void }) {
  switch (detail.kind) {
    case 'root': {
      const d: RootDetail = detail
      return (
        <>
          <div className="mm-drawer-summary">{d.summary}</div>
          <Section title="全局统计">
            <SnapshotGrid snap={d.stats} />
          </Section>
        </>
      )
    }
    case 'module': {
      const d: ModuleDetail = detail
      return (
        <>
          <PathTrail path={d.path} />
          {d.note && <div className="mm-callout">{d.note}</div>}
          <Section title="模块统计">
            <SnapshotGrid snap={d.stats} />
          </Section>
          {d.submodules.length > 0 && (
            <Section title={`子模块（${d.submodules.length}）`}>
              <div className="mm-list">
                {d.submodules.map((s) => (
                  <div key={s.code} className="mm-list-row">
                    <div className="mm-list-row-top">
                      <button type="button" className="mm-link" onClick={() => onSelectId(s.code)}>
                        {s.name}
                      </button>
                      <span className="mm-mono mm-list-sub-code">{s.code}</span>
                    </div>
                    <div className="mm-list-sub">
                      SPEC {s.specs} · FR {s.frs} · AC {s.acs} · 用例 {s.cases} · 测试点 {s.testpoints}
                    </div>
                  </div>
                ))}
              </div>
            </Section>
          )}
        </>
      )
    }
    case 'submodule': {
      const d: SubmoduleDetail = detail
      return (
        <>
          <PathTrail path={d.path} />
          <div className="mm-drawer-summary">
            {d.domainName} · <span className="mm-mono">{d.code}</span>
          </div>
          <Section title="子模块统计">
            <SnapshotGrid snap={d.stats} />
          </Section>
          {d.specs.length > 0 && (
            <Section title={`需求页（${d.specs.length}）`}>
              <div className="mm-list">
                {d.specs.map((s) => (
                  <div key={s.specId} className="mm-list-row">
                    <div className="mm-list-row-top">
                      <button type="button" className="mm-link" onClick={() => onSelectId(s.specId)}>
                        {s.specId}
                      </button>
                      <Tag tone={s.status === 'reviewing' ? 'reviewing' : s.status === 'must-blocked' ? 'blocked' : 'draft'}>
                        {s.status || '-'}
                      </Tag>
                    </div>
                    <div className="mm-list-label">{s.title}</div>
                    <div className="mm-list-sub">
                      FR {s.frs} · AC {s.acs} · 用例 {s.cases}
                    </div>
                  </div>
                ))}
              </div>
            </Section>
          )}
          {d.reqs.length > 0 && (
            <Section title={`独立需求 REQ（${d.reqs.length}）`}>
              <div className="mm-list">
                {d.reqs.map((r) => (
                  <div key={r.reqId} className="mm-list-row">
                    <div className="mm-list-row-top">
                      <button type="button" className="mm-link" onClick={() => onSelectId(r.reqId)}>
                        {r.reqId}
                      </button>
                      <Tag tone={r.status === 'ok' ? 'success' : r.status === 'missing' || r.status === 'conflict' ? 'danger' : 'warning'}>
                        {r.status || '-'}
                      </Tag>
                      <span className="mm-muted">用例 {r.cases}</span>
                    </div>
                    <div className="mm-list-label">{r.title}</div>
                  </div>
                ))}
              </div>
            </Section>
          )}
        </>
      )
    }
    case 'reqgroup': {
      const d = detail as import('../protocol.ts').ReqGroupDetail
      return (
        <>
          <PathTrail path={d.path} />
          <Section title="需求分组统计">
            <SnapshotGrid snap={d.stats} />
          </Section>
          <Section title={`REQ 列表（${d.reqs.length}）`}>
            <div className="mm-list">
              {d.reqs.map((r) => (
                <div key={r.reqId} className="mm-list-row">
                  <div className="mm-list-row-top">
                    <button type="button" className="mm-link" onClick={() => onSelectId(r.reqId)}>
                      {r.reqId}
                    </button>
                    <Tag tone={r.status === 'ok' ? 'success' : r.status === 'pending' ? 'warning' : 'danger'}>
                      {r.status || '-'}
                    </Tag>
                    <span className="mm-muted">用例 {r.cases}</span>
                  </div>
                  <div className="mm-list-label">{r.title}</div>
                  {(r.domain || r.group) && (
                    <div className="mm-list-sub">
                      {r.domain}/{r.group}
                    </div>
                  )}
                </div>
              ))}
            </div>
          </Section>
        </>
      )
    }
    case 'spec': {
      const d: SpecDetail = detail
      return (
        <>
          <PathTrail path={d.path} />
          <div className="mm-drawer-summary">{d.summary || '（无摘要）'}</div>
          <div className="mm-tag-row">
            <Tag tone={d.status === 'reviewing' ? 'reviewing' : d.status === 'must-blocked' ? 'blocked' : 'draft'}>{d.statusLabel || d.status}</Tag>
            {d.gateStatus && <Tag tone="warning">门禁 {d.gateStatus}</Tag>}
            {d.version && <Tag>v{d.version}</Tag>}
            {d.domainName && <Tag tone="accent">{d.domainName}</Tag>}
            {d.groupName && <Tag tone="info">{d.groupName}</Tag>}
          </div>
          <Section title="数量">
            <div className="mm-stat-grid">
              {(
                [
                  ['FR', d.counts.frs],
                  ['AC', d.counts.acs],
                  ['必须 AC', d.counts.must],
                  ['应当 AC', d.counts.should],
                  ['延后 AC', d.counts.deferred],
                  ['用例', d.counts.cases],
                  ['测试点', d.counts.testpoints],
                  ['业务规则', d.counts.brs],
                  ['风险', d.counts.risks],
                  ['开放问题', d.counts.openQuestions]
                ] as [string, number][]
              ).map(([k, v]) => (
                <div key={k} className="mm-stat-cell">
                  <b>{fmtNum(v)}</b>
                  <span>{k}</span>
                </div>
              ))}
            </div>
          </Section>
          <Section title="元信息">
            <dl className="mm-dl">
              <dt>SPEC ID</dt>
              <dd className="mm-mono">{d.specId}</dd>
              <dt>归属</dt>
              <dd>
                {d.domainName || d.domain || '-'} / {d.groupName}
                <span className="mm-muted">（{d.placementSource}）</span>
              </dd>
              <dt>原模块字段</dt>
              <dd>
                {d.module || '-'} / {d.domain || '-'}
              </dd>
              {d.revisionLabel && (
                <>
                  <dt>修订</dt>
                  <dd>{d.revisionLabel}</dd>
                </>
              )}
              {d.alsoIn.length > 0 && (
                <>
                  <dt>同时命中</dt>
                  <dd>{d.alsoIn.map((a) => a.label).join('、')}</dd>
                </>
              )}
            </dl>
          </Section>
          {d.tags.length > 0 && (
            <Section title="标签">
              <div className="mm-tag-row">
                {d.tags.map((t) => (
                  <Tag key={t}>{t}</Tag>
                ))}
              </div>
            </Section>
          )}
          {d.requirementIds.length > 0 && (
            <Section title={`关联 REQ（${d.requirementIds.length}）`}>
              <div className="mm-tag-row">
                {d.requirementIds.map((r) => (
                  <button
                    type="button"
                    key={r.id}
                    className="mm-chip-btn mm-req-chip"
                    onClick={() => onSelectId(r.id)}
                    title={`${r.title || r.id}（${r.id}）· 点击跳转到该需求节点`}
                  >
                    {r.title || r.id}
                  </button>
                ))}
              </div>
            </Section>
          )}
          {d.risks.length > 0 && (
            <Section title={`风险（${d.risks.length}）`}>
              <div className="mm-list">
                {d.risks.map((r, i) => (
                  <div key={i} className="mm-list-row">
                    <div className="mm-list-row-top">
                      <span className="mm-mono mm-list-code">{r.id || `R-${i + 1}`}</span>
                      {r.level && <Tag tone="warning">{r.level}</Tag>}
                    </div>
                    <div className="mm-list-label">{r.desc}</div>
                    {r.blast && <div className="mm-list-sub">影响：{r.blast}</div>}
                  </div>
                ))}
              </div>
            </Section>
          )}
          {d.openQuestions.length > 0 && (
            <Section title={`开放问题（${d.openQuestions.length}）`}>
              <div className="mm-list">
                {d.openQuestions.map((q, i) => (
                  <div key={i} className="mm-list-row">
                    <div className="mm-list-row-top">
                      <span className="mm-mono mm-list-code">{q.id || `Q-${i + 1}`}</span>
                      {q.owner && <Tag>{q.owner}</Tag>}
                    </div>
                    <div className="mm-list-label">{q.question}</div>
                  </div>
                ))}
              </div>
            </Section>
          )}
        </>
      )
    }
    case 'fr': {
      const d: FrDetail = detail
      return (
        <>
          <PathTrail path={d.path} />
          <div className="mm-tag-row">
            {d.tier && <Tag tone={tierTone(d.tier)}>{tierText(d.tier)}</Tag>}
            <Tag tone="info">AC {d.acCount}</Tag>
            <Tag tone={d.cases > 0 ? 'success' : 'danger'}>用例 {d.cases}</Tag>
            <Tag>测试点 {d.testpoints}</Tag>
          </div>
          <Section title="功能需求描述">
            <TextBlock text={d.text} />
            {d.title && d.title !== d.text && <div className="mm-muted mm-gap-top">标题：{d.title}</div>}
          </Section>
          <Section title={`验收标准（${d.acCount}）`} extra={`必须 ${d.mustAc} · 延后 ${d.deferredAc}`}>
            <div className="mm-list">
              {d.acs.map((a) => (
                <div key={a.acId} className="mm-list-row">
                  <div className="mm-list-row-top">
                    <button type="button" className="mm-link" onClick={() => onSelectId(a.acId)}>
                      {a.acId}
                    </button>
                    <Tag tone={tierTone(a.tier)}>{tierText(a.tier)}</Tag>
                    <span className={`mm-mini-dot dot-${a.cases > 0 ? 'ok' : a.testpoints > 0 ? 'partial' : 'bad'}`} />
                    <span className="mm-muted">用例 {a.cases}</span>
                  </div>
                  <div className="mm-list-label">{a.text}</div>
                </div>
              ))}
            </div>
          </Section>
        </>
      )
    }
    case 'ac': {
      const d: AcDetail = detail
      return (
        <>
          <PathTrail path={d.path} />
          <div className="mm-muted mm-small">
            {d.specId} · {d.specTitle}
            {d.frId ? ` · ${d.frId} ${d.frTitle}` : ''}
          </div>
          <div className="mm-tag-row">
            <Tag tone={tierTone(d.tier)}>{tierText(d.tier)}</Tag>
            {d.channelType && <Tag>{d.channelType}</Tag>}
            {d.blocked && <Tag tone="blocked">阻塞</Tag>}
            <Tag tone={d.casesTotal > 0 ? 'success' : d.testpoints.total > 0 ? 'warning' : 'danger'}>
              用例 {d.casesTotal}
            </Tag>
            <Tag tone="info">测试点 {d.testpoints.total}</Tag>
          </div>
          {d.criteria && (
            <Section title="验收标准（criteria）">
              <TextBlock text={d.criteria} />
            </Section>
          )}
          {(d.precondition || d.action || d.expected) && (
            <Section title="Given / When / Then">
              <dl className="mm-dl">
                {d.precondition && (
                  <>
                    <dt>前置</dt>
                    <dd>{d.precondition}</dd>
                  </>
                )}
                {d.action && (
                  <>
                    <dt>操作</dt>
                    <dd>{d.action}</dd>
                  </>
                )}
                {d.expected && (
                  <>
                    <dt>预期</dt>
                    <dd>{d.expected}</dd>
                  </>
                )}
              </dl>
            </Section>
          )}
          {(d.note || d.platform) && (
            <Section title="其他">
              <dl className="mm-dl">
                {d.note && (
                  <>
                    <dt>可构造性</dt>
                    <dd>{d.note}</dd>
                  </>
                )}
                {d.platform && (
                  <>
                    <dt>平台</dt>
                    <dd>{d.platform}</dd>
                  </>
                )}
              </dl>
            </Section>
          )}
          {d.brs.length > 0 && (
            <Section title={`业务规则（${d.brs.length}）`}>
              <div className="mm-list">
                {d.brs.map((b) => (
                  <div key={b.id} className="mm-list-row">
                    <div className="mm-list-row-top">
                      <span className="mm-mono mm-list-code">{b.id}</span>
                      {b.brType && <Tag tone="violet">{b.brType}</Tag>}
                    </div>
                    <div className="mm-list-label">{b.title || b.rule}</div>
                    {b.rule && b.title && <div className="mm-list-sub">{b.rule}</div>}
                  </div>
                ))}
              </div>
            </Section>
          )}
          {d.testpoints.total > 0 && (
            <Section title={`测试点（${d.testpoints.total}）`}>
              <DeviceStatRow label="端" stats={d.testpoints.byEndpoint} />
              <DeviceStatRow label="类型" stats={d.testpoints.byType} />
              <div className="mm-list mm-gap-top">
                {d.testpoints.items.slice(0, 20).map((tp) => (
                  <div key={tp.tpId} className="mm-list-row">
                    <div className="mm-list-row-top">
                      <button type="button" className="mm-link" onClick={() => onSelectId(`tp:${tp.tpId}`)}>
                        {tp.tpId}
                      </button>
                      <Tag>{tp.endpoint}</Tag>
                      {tp.tpType && <Tag tone={tp.tpType === '异常' ? 'warning' : 'info'}>{tp.tpType}</Tag>}
                      {tp.basisType && <Tag tone={tp.basisType === '事实' ? 'success' : 'neutral'}>{tp.basisType}</Tag>}
                    </div>
                    <div className="mm-list-label">{tp.trigger || '（无触发条件）'}</div>
                    {tp.expected && <div className="mm-list-sub">预期：{tp.expected}</div>}
                  </div>
                ))}
                {d.testpoints.items.length > 20 && (
                  <div className="mm-muted">还有 {d.testpoints.items.length - 20} 条，可在导图中展开测试点分组查看。</div>
                )}
              </div>
            </Section>
          )}
          <Section title={`关联用例（${d.casesTotal}）`}>
            <TcList items={d.testcases} />
          </Section>
        </>
      )
    }
    case 'req': {
      const d: ReqDetail = detail
      return (
        <>
          <PathTrail path={d.path} />
          <div className="mm-tag-row">
            <Tag tone={d.status === 'ok' ? 'success' : d.status === 'pending' ? 'warning' : 'danger'}>{d.statusLabel || d.status}</Tag>
            <Tag tone="violet">用例 {d.casesTotal}</Tag>
            {d.testpoints.total > 0 && <Tag tone="info">测试点 {d.testpoints.total}</Tag>}
            {d.interactionCount > 0 && <Tag>交互 {d.interactionCount}</Tag>}
          </div>
          <Section title="需求陈述">
            <TextBlock text={d.statement} />
          </Section>
          <Section title="验收说明">
            <TextBlock text={d.acceptance} />
          </Section>
          <Section title="归属">
            <dl className="mm-dl">
              <dt>模块</dt>
              <dd>
                {d.moduleName || d.moduleCode} <span className="mm-mono mm-muted">{d.moduleCode}</span>
              </dd>
              <dt>功能域 / 组</dt>
              <dd>
                {d.functionDomain || '-'} / {d.functionGroup || '-'}
              </dd>
              <dt>关联用例（links）</dt>
              <dd>{d.linkCount > 0 ? d.linkedCaseIds.join('、') : '无'}</dd>
            </dl>
          </Section>
          {d.issues.length > 0 && (
            <Section title={`问题（${d.issues.length}）`}>
              <div className="mm-list">
                {d.issues.map((it, i) => (
                  <div key={i} className="mm-list-row">
                    <div className="mm-list-label">{it}</div>
                  </div>
                ))}
              </div>
            </Section>
          )}
          {d.testpoints.total > 0 && (
            <Section title={`测试点（${d.testpoints.total}）`}>
              <DeviceStatRow label="端" stats={d.testpoints.byEndpoint} />
              <DeviceStatRow label="类型" stats={d.testpoints.byType} />
            </Section>
          )}
          <Section title={`挂载用例（${d.casesTotal}）`}>
            <TcList items={d.testcases} />
          </Section>
        </>
      )
    }
    case 'tc': {
      const d: TcDetail = detail
      const expectedEntries = (
        [
          ['功能', d.expected.functional],
          ['数据', d.expected.data],
          ['界面', d.expected.ui],
          ['提示', d.expected.message],
          ['状态', d.expected.state]
        ] as [string, string][]
      ).filter(([, v]) => v)
      const testDataEntries = (
        [
          ['有效', d.testData.valid],
          ['无效', d.testData.invalid],
          ['边界', d.testData.boundary],
          ['特殊', d.testData.special]
        ] as [string, string][]
      ).filter(([, v]) => v)
      return (
        <>
          <PathTrail path={d.path} />
          <div className="mm-tag-row">
            <Tag tone={prioTone(d.priority)}>{d.priority || '-'}</Tag>
            <Tag tone={d.executionMode === '自动化' ? 'auto' : d.executionMode === '手动' ? 'manual' : 'semi'}>
              {d.executionMode || '未标注'}
            </Tag>
            <Tag tone={d.status === 'draft' ? 'draft' : 'success'}>{d.status || '-'}</Tag>
            {d.coverageType && <Tag tone="info">{d.coverageType}</Tag>}
            {d.caseType && <Tag>{d.caseType}</Tag>}
          </div>
          {d.priorityReason && (
            <Section title="优先级理由">
              <TextBlock text={d.priorityReason} />
            </Section>
          )}
          <Section title="基础信息">
            <dl className="mm-dl">
              <dt>测试点</dt>
              <dd>{d.testPoint || '—'}</dd>
              <dt>套件</dt>
              <dd>{d.suiteTitle || '—'}</dd>
              <dt>模块</dt>
              <dd>
                {d.moduleName || '—'} {d.subModule ? `/ ${d.subModule}` : ''}
              </dd>
              <dt>层级 / 方法</dt>
              <dd>
                {[d.level, d.designMethod, d.environment].filter(Boolean).join(' · ') || '—'}
              </dd>
              <dt>父节点</dt>
              <dd className="mm-mono">{d.parentTreeId}</dd>
              {d.reqIds.length > 0 && (
                <>
                  <dt>关联 REQ</dt>
                  <dd>
                    <div className="mm-tag-row">
                      {d.reqIds.map((r) => (
                        <button
                          type="button"
                          key={r.id}
                          className="mm-chip-btn mm-req-chip"
                          onClick={() => onSelectId(r.id)}
                          title={`${r.title || r.id}（${r.id}）· 点击跳转到该需求节点`}
                        >
                          {r.title || r.id}
                        </button>
                      ))}
                    </div>
                  </dd>
                </>
              )}
            </dl>
          </Section>
          {d.preconditions && (
            <Section title="前置条件">
              <TextBlock text={d.preconditions} />
            </Section>
          )}
          {testDataEntries.length > 0 && (
            <Section title="测试数据">
              <dl className="mm-dl">
                {testDataEntries.map(([k, v]) => (
                  <div key={k} className="mm-dl-row">
                    <dt>{k}</dt>
                    <dd>{v}</dd>
                  </div>
                ))}
              </dl>
            </Section>
          )}
          <Section title={`测试步骤（${d.steps.length}）`}>
            {d.steps.length === 0 ? (
              <div className="mm-muted">暂无步骤</div>
            ) : (
              <div className="mm-steps">
                {d.steps.map((s, i) => (
                  <div key={i} className="mm-step">
                    <div className="mm-step-no">{s.step}</div>
                    <div className="mm-step-body">
                      {s.action && <div className="mm-step-action">{s.action}</div>}
                      {s.input && <div className="mm-step-meta">输入：{s.input}</div>}
                      {s.expected && <div className="mm-step-meta">预期：{s.expected}</div>}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </Section>
          {expectedEntries.length > 0 && (
            <Section title="预期结果">
              <dl className="mm-dl">
                {expectedEntries.map(([k, v]) => (
                  <div key={k} className="mm-dl-row">
                    <dt>{k}</dt>
                    <dd>{v}</dd>
                  </div>
                ))}
              </dl>
            </Section>
          )}
          {d.postconditions && (
            <Section title="后置条件">
              <TextBlock text={d.postconditions} />
            </Section>
          )}
          {d.risks.length > 0 && (
            <Section title={`风险（${d.risks.length}）`}>
              <div className="mm-list">
                {d.risks.map((r, i) => (
                  <div key={i} className="mm-list-row">
                    <div className="mm-list-label">{r}</div>
                  </div>
                ))}
              </div>
            </Section>
          )}
        </>
      )
    }
    case 'tp': {
      const d: TpDetail = detail
      return (
        <>
          <PathTrail path={d.path} />
          <div className="mm-tag-row">
            <Tag>{d.endpoint}</Tag>
            {d.tpType && <Tag tone={d.tpType === '异常' ? 'warning' : 'info'}>{d.tpType}</Tag>}
            {d.basisType && <Tag tone={d.basisType === '事实' ? 'success' : 'neutral'}>{d.basisType}</Tag>}
          </div>
          <Section title="触发条件">
            <TextBlock text={d.trigger} />
          </Section>
          <Section title="样例数据">
            <TextBlock text={d.sampleData} mono />
          </Section>
          <Section title="预期">
            <TextBlock text={d.expected} />
          </Section>
          <Section title="依据">
            <TextBlock text={d.basis} />
          </Section>
          <Section title="失败影响">
            <TextBlock text={d.failureImpact} />
          </Section>
          <Section title="元信息">
            <dl className="mm-dl">
              <dt>测试点 ID</dt>
              <dd className="mm-mono">{d.tpId}</dd>
              <dt>挂载 AC/REQ</dt>
              <dd className="mm-mono">{d.acId}</dd>
              <dt>子模块</dt>
              <dd className="mm-mono">{d.submoduleId}</dd>
              <dt>来源</dt>
              <dd>{d.source || '—'}</dd>
            </dl>
          </Section>
        </>
      )
    }
    case 'tpgroup': {
      const d: TpGroupDetail = detail
      return (
        <>
          <PathTrail path={d.path} />
          <Section title={`测试点（${d.total}）`}>
            <DeviceStatRow label="端" stats={d.byEndpoint} />
            <DeviceStatRow label="类型" stats={d.byType} />
            <DeviceStatRow label="依据" stats={d.byBasis} />
          </Section>
          <Section title="列表">
            <div className="mm-list">
              {d.items.map((tp) => (
                <div key={tp.tpId} className="mm-list-row">
                  <div className="mm-list-row-top">
                    <button type="button" className="mm-link" onClick={() => onSelectId(`tp:${tp.tpId}`)}>
                      {tp.tpId}
                    </button>
                    <Tag>{tp.endpoint}</Tag>
                    {tp.tpType && <Tag tone={tp.tpType === '异常' ? 'warning' : 'info'}>{tp.tpType}</Tag>}
                    {tp.basisType && <Tag tone={tp.basisType === '事实' ? 'success' : 'neutral'}>{tp.basisType}</Tag>}
                  </div>
                  <div className="mm-list-label">{tp.trigger || '（无触发条件）'}</div>
                  {tp.expected && <div className="mm-list-sub">预期：{tp.expected}</div>}
                </div>
              ))}
            </div>
          </Section>
        </>
      )
    }
    default:
      return null
  }
}

// ── 启动 ────────────────────────────────────────────────────────────────────

const container = document.getElementById('app')
if (container) {
  createRoot(container).render(
    <ReactFlowProvider>
      <Panel />
    </ReactFlowProvider>
  )
}

// 供类型检查使用的占位（防止 tree-shake 报未使用）
void ((_: Badge | undefined): void => undefined)
