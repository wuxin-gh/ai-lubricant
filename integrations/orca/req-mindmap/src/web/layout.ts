// 横向左→右 tidy 树布局：使用 d3-hierarchy 做树遍历与后序汇总，
// 按每个节点的真实卡片高度堆叠子树，避免等高叶子导致画布被撑爆。
import { hierarchy } from 'd3-hierarchy'
import type { Edge, Node } from '@xyflow/react'
import type { NodeKind, NodeSummary } from '../protocol.ts'

export type Lens = 'all' | 'cases' | 'gaps'

export const NODE_SIZE: Record<NodeKind, { w: number; h: number }> = {
  root: { w: 244, h: 106 },
  module: { w: 206, h: 94 },
  submodule: { w: 206, h: 92 },
  spec: { w: 290, h: 120 },
  fr: { w: 258, h: 110 },
  ac: { w: 308, h: 126 },
  reqgroup: { w: 224, h: 92 },
  req: { w: 276, h: 112 },
  tc: { w: 312, h: 114 },
  tpgroup: { w: 236, h: 108 },
  tp: { w: 340, h: 138 }
}

/** 宽屏编辑区用：适度放大卡片尺寸，配合字号与间距提升可读性。 */
export const WIDE_SCALE = 1.2

/**
 * 宽屏下「叶子卡片」的高度压缩：模块/子模块/需求页用 WIDE_SCALE 后的高度，FR / AC / REQ /
 * 用例 / 测试点这类叶子卡片更矮，让「一列多张叶子」的首屏能整体 fit 到 60%+ 而不糊。
 * （宽屏卡片一整列叶子叠起来最容易把画布撑高。）
 */
export const WIDE_LEAF_SHRINK = 0.72

// 测试点保留副标题与全部徽章，不能套用隐藏内容的宽屏叶子压缩。
const LEAF_KINDS = new Set<NodeKind>(['fr', 'ac', 'req', 'tc'])

export function nodeSize(kind: NodeKind, scale = 1): { w: number; h: number } {
  const base = NODE_SIZE[kind]
  if (scale === 1) return base
  const hScale = 1 + (scale - 1) * 0.55
  if (scale >= WIDE_SCALE && LEAF_KINDS.has(kind)) {
    return { w: Math.round(base.w * scale), h: Math.round(base.h * hScale * WIDE_LEAF_SHRINK) }
  }
  return { w: Math.round(base.w * scale), h: Math.round(base.h * hScale) }
}

export const KIND_LABEL: Record<NodeKind, string> = {
  root: '系统',
  module: '模块',
  submodule: '子模块',
  spec: '需求页',
  fr: 'FR',
  ac: 'AC',
  reqgroup: '需求分组',
  req: 'REQ',
  tc: '用例',
  tpgroup: '测试点',
  tp: '测试点'
}

export const PALETTE = [
  '#7898b6',
  '#829c9a',
  '#9698b5',
  '#8ca6ad',
  '#a39ab2',
  '#789eaa',
  '#a29c8c',
  '#8299b0',
  '#9ca994',
  '#8b9cab',
  '#a18f9e',
  '#8ca3a3',
  '#9a9eb1',
  '#819ca5',
  '#929eac'
]

export function buildModuleColors(moduleIds: string[]): Record<string, string> {
  const map: Record<string, string> = {}
  moduleIds.forEach((id, i) => {
    map[id] = PALETTE[i % PALETTE.length]
  })
  map.root = '#84a3c4'
  map.unmapped = '#b3a58c'
  return map
}

export interface MindFlowNodeData extends Record<string, unknown> {
  summary: NodeSummary
  color: string
  /** 卡片尺寸倍率，节点组件据此设置宽高（1 = 侧栏默认） */
  cardScale: number
  /** 徽章换行加高的额外高度（与布局块高保持一致） */
  heightBonus: number
  expanded: boolean
  loading: boolean
  selected: boolean
  onPath: boolean
  dimmed: boolean
  /** root 卡片的聚焦提示（编辑区首屏示范分支） */
  focusHint: string | null
  onToggle: (id: string) => void
  onSelect: (id: string) => void
  onFocus: (id: string) => void
}

export type MindFlowNode = Node<MindFlowNodeData, 'mind'>

export interface FlowInput {
  rootId: string | null
  nodes: Record<string, NodeSummary>
  children: Record<string, string[]>
  expanded: Record<string, boolean>
  loading: Record<string, boolean>
  selectedId: string | null
  pathIds: Set<string>
  moduleColors: Record<string, string>
  lens: Lens
  /** 仅渲染 root 下这几个子节点（编辑区首屏聚焦示范分支用；null/未传 = 全部模块） */
  rootChildrenFilter?: string[] | null
  /** 聚焦示范分支时 root 卡片上的提示文案 */
  focusHint?: string | null
  /** 卡片尺寸倍率（1 = 默认侧栏尺寸；编辑区宽屏传 WIDE_SCALE） */
  scale?: number
  /** 额外高度（徽章换行时按需加高，保证徽章多的卡片不被裁切） */
  extraHeight?: (s: NodeSummary) => number
  onToggle: (id: string) => void
  onSelect: (id: string) => void
  onFocus: (id: string) => void
}

const HGAP = 62
const VGAP = 12

/**
 * 估算当前展开树在给定视口下的自适应缩放（只用于「挑首屏示范分支」，不参与真实渲染）。
 * 按与实际布局相同的规则（各深度最大卡片宽度 → 列 x、后序子树高度 → 总高）算内容包围盒，
 * 再用 fitAllNodes 的公式换算缩放（宽屏夹在 [0.55, 0.95]）。
 * rootShown：root 展开时只算这几个子节点（与 focusModules 一致）。
 */
export function estimateFitZoom(input: {
  rootId: string
  nodes: Record<string, NodeSummary>
  children: Record<string, string[]>
  expanded: Record<string, boolean>
  rootShown: Set<string>
  scale: number
  viewport: { width: number; height: number }
  minZoom: number
  pad: number
  extraHeight?: (s: NodeSummary) => number
}): number {
  const { rootId, nodes, children, expanded, rootShown, scale, viewport, minZoom, pad } = input
  const extraHeight = input.extraHeight ?? (() => 0)
  if (!nodes[rootId]) return 1
  let maxDepth = 0
  const maxW = new Map<number, number>()
  const grow = (id: string, depth: number): number => {
    const size = nodeSize(nodes[id].kind, scale)
    const ownH = size.h + extraHeight(nodes[id])
    maxDepth = Math.max(maxDepth, depth)
    maxW.set(depth, Math.max(maxW.get(depth) ?? 0, size.w))
    let kids = expanded[id] ? (children[id] ?? []).filter((cid) => Boolean(nodes[cid])) : []
    if (depth === 0) kids = kids.filter((cid) => rootShown.has(cid))
    if (kids.length === 0) return ownH
    let total = (kids.length - 1) * VGAP
    for (const cid of kids) total += grow(cid, depth + 1)
    return Math.max(ownH, total)
  }
  const bh = grow(rootId, 0)
  let bw = 0
  for (let d = 0; d <= maxDepth; d++) bw += (d > 0 ? HGAP : 0) + (maxW.get(d) ?? 0)
  const zx = (viewport.width * (1 - pad * 2)) / Math.max(1, bw)
  const zy = (viewport.height * (1 - pad * 2)) / Math.max(1, bh)
  return Math.max(minZoom, Math.min(0.95, Math.min(zx, zy)))
}

interface TreeData {
  id: string
  depth: number
  children?: TreeData[]
}

export function computeFlow(input: FlowInput): { nodes: MindFlowNode[]; edges: Edge[] } {
  const { rootId, nodes, children, expanded, loading, selectedId, pathIds, moduleColors, lens } = input
  const scale = input.scale ?? 1
  const extraHeight = input.extraHeight ?? (() => 0)
  const nodeH = (s: NodeSummary): number => nodeSize(s.kind, scale).h + extraHeight(s)
  const rootFilter = input.rootChildrenFilter && input.rootChildrenFilter.length > 0 ? new Set(input.rootChildrenFilter) : null
  const focusHint = input.focusHint ?? null
  if (!rootId || !nodes[rootId]) return { nodes: [], edges: [] }

  const makeTree = (id: string, depth: number): TreeData => {
    let kids = expanded[id] ? (children[id] ?? []).filter((cid) => Boolean(nodes[cid])) : []
    if (depth === 0 && rootFilter) kids = kids.filter((cid) => rootFilter.has(cid))
    return kids.length > 0 ? { id, depth, children: kids.map((cid) => makeTree(cid, depth + 1)) } : { id, depth }
  }

  const rootData = makeTree(rootId, 0)
  const hier = hierarchy<TreeData>(rootData, (d) => d.children)

  // lens 过滤：只给「值得关注」的节点与其祖先保留亮度
  const keep = new Set<string>()
  if (lens === 'all') {
    hier.each((n) => keep.add(n.data.id))
  } else {
    const markPath = (n: { data: { id: string }; parent: { data: { id: string }; parent: unknown } | null }) => {
      keep.add(n.data.id)
      let p: any = n.parent
      while (p) {
        keep.add(p.data.id)
        p = p.parent
      }
    }
    hier.each((n) => {
      const s = nodes[n.data.id]
      if (!s) return
      if (lens === 'cases') {
        if (s.kind === 'root' || s.kind === 'module' || s.kind === 'submodule' || s.kind === 'spec' || s.kind === 'fr' || s.kind === 'ac' || s.kind === 'req') {
          if (s.tcCount > 0 || s.kind === 'root') markPath(n)
        } else if (s.kind === 'tc') {
          markPath(n)
        }
      } else if (lens === 'gaps') {
        if (s.kind === 'root' || (s.kind === 'ac' && s.dot === 'bad')) markPath(n)
      }
    })
  }

  // 各深度最大卡片宽度 → 列 x 坐标
  const maxW = new Map<number, number>()
  let maxDepth = 0
  hier.eachBefore((n) => {
    const d = n.data.depth
    maxDepth = Math.max(maxDepth, d)
    const w = nodeSize(nodes[n.data.id].kind, scale).w
    maxW.set(d, Math.max(maxW.get(d) ?? 0, w))
  })
  const colX: number[] = [0]
  for (let d = 1; d <= maxDepth; d++) {
    colX[d] = colX[d - 1] + (maxW.get(d - 1) ?? 200) + HGAP
  }

  // 后序计算每棵子树占用的纵向高度
  const blockH = new Map<TreeData, number>()
  hier.eachAfter((n) => {
    const own = nodeH(nodes[n.data.id])
    if (!n.children || n.children.length === 0) {
      blockH.set(n.data, own)
      return
    }
    let total = 0
    n.children.forEach((c, i) => {
      if (i > 0) total += VGAP
      total += blockH.get(c.data) ?? 0
    })
    blockH.set(n.data, Math.max(own, total))
  })

  const positions = new Map<string, { x: number; y: number }>()
  const place = (n: (typeof hier), top: number): number => {
    const data = n.data
    const size = nodeSize(nodes[data.id].kind, scale)
    const eh = extraHeight(nodes[data.id])
    const h = blockH.get(data) ?? size.h
    let centerY: number
    if (!n.children || n.children.length === 0) {
      centerY = top + h / 2
    } else {
      let childrenTotal = 0
      n.children.forEach((c, i) => {
        if (i > 0) childrenTotal += VGAP
        childrenTotal += blockH.get(c.data) ?? 0
      })
      let cursor = top + (h - childrenTotal) / 2
      const centers: number[] = []
      for (const c of n.children) {
        const ch = blockH.get(c.data) ?? 0
        centers.push(place(c, cursor))
        cursor += ch + VGAP
      }
      centerY = (centers[0] + centers[centers.length - 1]) / 2
    }
    positions.set(data.id, { x: colX[data.depth] ?? 0, y: centerY - (size.h + eh) / 2 })
    return centerY
  }
  place(hier, 0)

  const colorOf = (summary: NodeSummary): string => {
    if (summary.kind === 'root') return moduleColors.root || '#84a3c4'
    return moduleColors[summary.moduleCode || ''] || moduleColors.root || '#84a3c4'
  }

  const flowNodes: MindFlowNode[] = []
  const flowEdges: Edge[] = []

  hier.each((n) => {
    const id = n.data.id
    const summary = nodes[id]
    if (!summary) return
    const pos = positions.get(id) ?? { x: 0, y: 0 }
    const isSelected = selectedId === id
    const onPath = !isSelected && pathIds.has(id)
    const isDimmed = lens !== 'all' && !keep.has(id)
    const size = nodeSize(summary.kind, scale)
    const eh = extraHeight(summary)
    flowNodes.push({
      id,
      type: 'mind',
      position: pos,
      width: size.w,
      height: size.h + eh,
      data: {
        summary,
        color: colorOf(summary),
        cardScale: scale,
        heightBonus: eh,
        focusHint: summary.kind === 'root' ? focusHint : null,
        expanded: Boolean(expanded[id]),
        loading: Boolean(loading[id]),
        selected: isSelected,
        onPath,
        dimmed: isDimmed,
        onToggle: input.onToggle,
        onSelect: input.onSelect,
        onFocus: input.onFocus
      },
      draggable: false,
      selectable: false,
      connectable: false,
      zIndex: isSelected ? 20 : onPath ? 10 : 1
    })
    if (n.parent) {
      const parentId = n.parent.data.id
      const edgeOnPath = pathIds.has(parentId) && pathIds.has(id) && (selectedId === id || pathIds.has(selectedId ?? ''))
      const edgeDimmed = isDimmed && (lens as Lens) !== 'all'
      flowEdges.push({
        id: `e:${parentId}->${id}`,
        source: parentId,
        target: id,
        type: 'default',
        style: edgeOnPath
          ? { stroke: 'var(--mm-accent)', strokeWidth: 2.8, opacity: 0.95 }
          : { stroke: colorOf(summary), strokeWidth: 1.7, opacity: edgeDimmed ? 0.1 : 0.5 }
      })
    }
  })

  return { nodes: flowNodes, edges: flowEdges }
}
