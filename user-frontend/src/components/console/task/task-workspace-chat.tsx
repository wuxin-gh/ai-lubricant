import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { IconChevronDown } from "@tabler/icons-react"
import { toast } from "sonner"

import {
  cancelUserTask,
  listUserTaskEvents,
  sendUserTaskMessage,
  uploadUserTaskAttachment,
  userTaskEventsUrl,
  type UserTaskAttachment,
  type UserTaskEventRow,
} from "@/api/userTaskClient"
import { MessageItem, type MessageType } from "@/components/console/task/message"
import { PlanStepsBlock } from "@/components/console/task/chat-panel"
import type { TaskPlan } from "@/components/console/task/task-shared"
import {
  EditorSessionStreamClient,
  type EditorSessionSubAgent,
} from "@/components/console/editor/editor-session-stream-client"
import {
  reduceItems,
  type AgentId,
  type NormalizedItem,
} from "@/components/console/task/item-to-message"
import { SubagentSideRail } from "@/components/console/task/subagent-side-rail"
import { SubagentDetailDialog } from "@/components/console/task/subagent-detail-dialog"
import { SubagentInlineEntry } from "@/components/console/task/subagent-inline-entry"
import { ScrollArea } from "@/components/ui/scroll-area"
import { TokenProgressPopover } from "@/components/console/agent/token-progress-popover"
import MessageComposer from "@/components/console/chat/message-composer"
import { ReasoningEffortMenu, type ReasoningEffort } from "@/components/console/chat/reasoning-effort"
import { TurnNavigator } from "@/components/console/chat/turn-navigator"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Spinner } from "@/components/ui/spinner"
import { formatTokens } from "@/utils/common"

/**
 * 任务对话面板。实时轮次来自任务的 SSE 事件流（节点运行时事件被后端桥接成 JSON，
 * 归一为共享 MessageType）；历史轮次从任务的网关请求日志重建，所以刚打开的任务也能
 * 看到过往对话。两者都喂给共享的消息渲染器（MessageItem/MessageType）。
 *
 * 流式 reducer 直接复用编辑器侧的 EditorSessionStreamClient——任务事件流与编辑器会话
 * 事件流后端都桥接同一个 follow_session_events，事件 JSON 形状完全一致，只是 URL 不同。
 */

/**
 * Rebuild one visible message from a persisted conversation item.
 *
 * The stored shape is the same normalized `item` the live stream carries (see
 * EditorSessionStreamClient), so replay and live rendering agree by construction
 * instead of each decoding a provider's own shape. One row is one item; the
 * item's own `id` is reused so a re-sent item replaces rather than duplicates.
 */
/** Parse one persisted row into the shared NormalizedItem + agentId shape. */
function rowToItem(row: UserTaskEventRow): { item: NormalizedItem; agentId: AgentId; seq: number } | null {
  const root = row.payload && typeof row.payload === "object" ? row.payload as Record<string, unknown> : {}
  const item = root.item && typeof root.item === "object" ? root.item as Record<string, unknown> : null
  if (!item) return null
  return {
    item: item as unknown as NormalizedItem,
    agentId: typeof root.agent_id === "string" ? root.agent_id : "",
    seq: row.seq,
  }
}

/** Reduce persisted rows into (messages, subAgents) via the shared mapper. */
function eventRowsToMessages(rows: UserTaskEventRow[]): {
  messages: MessageType[]
  subAgents: EditorSessionSubAgent[]
} {
  const items = rows.map(rowToItem).filter(Boolean) as { item: NormalizedItem; agentId: AgentId; seq: number }[]
  return reduceItems(items)
}

const PAGE_SIZE = 7

/**
 * 任务可交互的状态：仅 pending / processing 能收消息，finished / error 只读。
 * 但仅有状态还不够——还必须有活跃运行时（node_session_id）。存储态任务（没选
 * 节点/节点服务没起导致没派发）即便 pending 也没有运行时，发消息会 409、
 * 开 SSE 会无限 409 重连，所以这里同时要求 node_session_id 存在。
 */
function isInteractiveStatus(status: string): boolean {
  return status === "processing" || status === "pending"
}

export default function TaskWorkspaceChat({
  taskId,
  status,
  nodeSessionId,
  nodeId,
  dispatchError,
  runtimeStage,
  active,
  contextUsage,
  onContextUsage,
  onSubAgents,
  onPendingApprovals,
  modelLabel,
  models,
  onSwitchModel,
  modeOptions,
  onSwitchMode,
  reasoningEffort,
  onSwitchReasoningEffort,
  onRestartRuntime,
  onStartRuntime,
  totalTokens = 0,
  modelMaxTokens,
  activeSubAgentId,
  onSelectSubAgent,
  onSessionTerminal,
}: {
  taskId: string
  /** 任务状态（pending / processing / finished / error），决定是否可发消息。 */
  status: string
  /** 活跃运行时句柄；为空表示任务没派发，不能开 SSE 也不能发消息。 */
  nodeSessionId?: string | null
  /** 任务绑定的执行节点；有节点但无 session 时允许首条消息懒派发。 */
  nodeId?: string | null
  /** 派发失败原因（workspace_state=dispatch_failed 时非空）。 */
  dispatchError?: string | null
  /**
   * 节点上报的最近一步准备阶段（准备工作目录 / 拉取代码 / 检查运行环境 / 启动运行环境）。
   * 用来在失败时指出「卡在哪一步」，而不是只说一句失败。
   */
  /**
   * 节点上报的环境准备步骤。`preparing` 为真表示还在准备（未失败、未就绪），
   * 此时任务不可输入；`ok===false` 表示卡在 `label` 这一步，`detail` 是原因。
   */
  runtimeStage?: {
    stage?: string | null
    label?: string | null
    ok?: boolean
    detail?: string | null
    index?: number
    total?: number
    preparing?: boolean
  } | null
  active: boolean
  /** 当前上下文窗口占用（由父组件持有，流变化时同步）。 */
  contextUsage?: { size: number | null; used: number | null }
  /** 流上报的上下文窗口占用，上抛给工作区。 */
  onContextUsage?: (usage: { size: number | null; used: number | null }) => void
  /** 本任务流里出现的子 Agent，上抛给工作区侧栏。 */
  onSubAgents?: (agents: EditorSessionSubAgent[]) => void
  /** 等待用户裁决的审批 id，上抛用于红点提醒。 */
  onPendingApprovals?: (ids: string[]) => void
  /** 当前模型/模式的可读标签，在输入框工具区显示。 */
  modelLabel?: { model?: string | null; mode?: string | null }
  /** 当前任务允许切换的模型集合。 */
  models?: string[]
  /** 模型切换回调；任务无运行时也可先改快照。 */
  onSwitchModel?: (modelId: string) => void | Promise<void>
  /** 可选模式集合（value/label）；空则不展示模式切换。 */
  modeOptions?: Array<{ value: string; label: string }>
  /** 模式切换回调；写任务快照，下一轮消息生效。 */
  onSwitchMode?: (mode: string) => void | Promise<void>
  /** 任务级思考等级；写任务配置快照，下一轮消息生效。 */
  reasoningEffort?: ReasoningEffort
  onSwitchReasoningEffort?: (effort: ReasoningEffort) => void | Promise<void>
  /** 重启运行时（清空上下文）回调。 */
  onRestartRuntime?: () => void | Promise<void>
  /** 为存储态任务启动或重试运行时。 */
  onStartRuntime?: () => void | Promise<void>
  /** 该任务累计消耗 token 数，输入区显示。 */
  totalTokens?: number
  /** 当前模型最大上下文 token（来自任务父 Key 的模型列表）。 */
  modelMaxTokens?: number
  /** 选中查看的子 Agent id；空表示未打开任何子 Agent 详情。
   * 子 Agent 列表由本组件自己从「回放 + 实时」合并得出（不再由父组件传入），
   * 因为只有这里同时握有两个来源；父组件仍通过 onSubAgents 拿到合并结果。 */
  activeSubAgentId?: string | null
  /** 点击子 Agent 块查看其对话；null 表示返回主对话。 */
  onSelectSubAgent?: (id: string | null) => void
  /** 会话终止（result 帧）时回调：任务状态已在服务端落库，用于回拉详情刷新状态徽标。 */
  onSessionTerminal?: () => void
}) {
  // Conversation history comes from ONE source: the persisted item timeline
  // (mc_task_events). request_logs is billing/attempt telemetry — mixing it in
  // duplicated replies and turned each upstream retry into its own bubble.
  const [eventRows, setEventRows] = useState<UserTaskEventRow[]>([])
  const [historyCursor, setHistoryCursor] = useState<number | null>(null)
  const [hasMoreHistory, setHasMoreHistory] = useState(false)
  const [historyLoading, setHistoryLoading] = useState(false)
  const [loading, setLoading] = useState(true)
  const [sending, setSending] = useState(false)
  const [starting, setStarting] = useState(false)
  const [draft, setDraft] = useState("")
  const [liveMessages, setLiveMessages] = useState<MessageType[]>([])
  const [liveSubAgents, setLiveSubAgents] = useState<EditorSessionSubAgent[]>([])
  const [plan, setPlan] = useState<TaskPlan>({ entries: [], version: 0 })
  const [running, setRunning] = useState(false)
  const [compactPending, setCompactPending] = useState(false)
  // 实时事件流上报的终态错误（如节点控制面不可用）。SSE 在流内通过
  // event: error 抛出，没有这条 banner 用户只会看到「连接断开」却不知真因。
  const [streamError, setStreamError] = useState<string | null>(null)
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const clientRef = useRef<EditorSessionStreamClient | null>(null)
  // 最近一次发出去的轮次（原文 + 附件）。失败后的「重新发送」要重发的是这一条，
  // 而不是另造一句 prompt —— 用 ref 而非 state：它只在点击时读取，不该触发重渲染。
  const lastTurnRef = useRef<{ content: string; attachments: UserTaskAttachment[] } | null>(null)
  const interactive = isInteractiveStatus(status)
  // 没有运行时句柄就不能开 SSE / 发消息（存储态任务）。有句柄但状态非 processing
  // 也只能只读，所以「真正可交互」= 两者都满足。
  const hasRuntime = Boolean(nodeSessionId)
  const hasNode = Boolean(nodeId)
  const canStart = !hasRuntime && interactive && hasNode
  const canRestartAfterError = hasRuntime && status === "error" && Boolean(onRestartRuntime)
  // 节点还在准备环境（建目录 / 拉代码 / 检查并启动运行环境）时不能收消息：
  // runtime 进程尚未就绪，此刻发送只会 409 或写进一个马上被替换的 stdin。
  // 服务端已经算好 preparing，前端不再自己按阶段名推导，避免两边判断漂移。
  const preparing = Boolean(runtimeStage?.preparing)
  const canInteract = interactive && hasRuntime && !preparing
  // 上下文用量：流上报 size/used 时用它做进度；否则回退累计 token 作输入、上限未知。
  const ctxSize = contextUsage?.size ?? 0
  const ctxUsed = contextUsage?.used ?? 0

  // 任务处于「跑不起来」的各形态时，空态要给用户的一句话 + 一个动作。所有分支
  // 都是同一个句式：出什么事了 →（原因）→ 点这里重试/等谁来处理。
  const blocked = useMemo(() => {
    const runStart = () => {
      if (!onStartRuntime) return
      void Promise.resolve(onStartRuntime()).catch((error: unknown) =>
        toast.error(error instanceof Error ? error.message : "启动失败"))
    }
    const runRestart = () => {
      if (!onRestartRuntime) return
      void Promise.resolve(onRestartRuntime()).catch((error: unknown) =>
        toast.error(error instanceof Error ? error.message : "重新运行失败"))
    }
    // 环境还在准备：这一段过去完全不可见——任务刚建好就被标成「运行中」，而真正
    // 耗时的 clone / 启动运行环境什么都不显示。现在按节点上报的步骤逐步展示，
    // 并且此时不能发消息（运行时还没起来，发了必然失败）。
    if (preparing && runtimeStage) {
      const step = runtimeStage.index && runtimeStage.total
        ? `（第 ${runtimeStage.index}/${runtimeStage.total} 步）`
        : ""
      return {
        title: `正在准备运行环境${step}`,
        reason: runtimeStage.detail || `${runtimeStage.label || "准备中"}…请稍候，准备好后即可开始对话。`,
        actionLabel: "",
        onAction: null,
      }
    }
    if (canRestartAfterError) {
      // 会话派发成功但 agent 启动失败（如节点运行环境缺失）。原因已由服务端
      // 翻译成用户语言写入 dispatch_error；没有就给通用兜底。
      // 节点会逐步上报准备阶段，失败那一步带 ok=false —— 有它就能把标题从
      // 笼统的「没能运行起来」换成具体卡在哪一步。
      const failedStep = runtimeStage && runtimeStage.ok === false ? runtimeStage.label : ""
      return {
        title: failedStep ? `任务卡在「${failedStep}」这一步` : "任务没能运行起来",
        reason: dispatchError
          || (runtimeStage && runtimeStage.ok === false ? runtimeStage.detail : "")
          || "节点的运行环境启动失败，未返回具体原因。可点击重试；若持续失败，请联系管理员检查节点。",
        actionLabel: "重新运行",
        onAction: runRestart,
      }
    }
    if (!hasRuntime && dispatchError && canStart) {
      return {
        title: "任务没能运行起来",
        reason: dispatchError,
        actionLabel: "重新运行",
        onAction: runStart,
      }
    }
    if (!hasRuntime && dispatchError) {
      // 没有句柄且不可重试：通常是节点被删/吊销，重建任务才有解。
      return {
        title: "任务没能运行起来",
        reason: `${dispatchError}（当前无法自动重试，请联系管理员处理节点后再试）`,
        actionLabel: "",
        onAction: null,
      }
    }
    if (!hasRuntime && canStart) {
      return {
        title: "任务还没开始",
        reason: "点击下方按钮开始，或直接在输入框发送第一条消息。",
        actionLabel: "开始运行",
        onAction: runStart,
      }
    }
    if (!hasRuntime && hasNode) {
      return {
        title: "任务还没开始",
        reason: "任务尚未调度到节点，请稍后重试。",
        actionLabel: "",
        onAction: null,
      }
    }
    if (!hasRuntime) {
      return {
        title: "任务没有可用的执行节点",
        reason: "请联系管理员为任务分配执行节点。",
        actionLabel: "",
        onAction: null,
      }
    }
    return null
  }, [canRestartAfterError, canStart, dispatchError, hasNode, hasRuntime, onRestartRuntime, onStartRuntime, preparing, runtimeStage])

  const load = useCallback(async (before: number | null, append: boolean) => {
    const viewport = append ? scrollRef.current?.querySelector<HTMLElement>("[data-radix-scroll-area-viewport]") : null
    const previousHeight = viewport?.scrollHeight || 0
    if (append) setHistoryLoading(true)
    else setLoading(true)
    try {
      const page = await listUserTaskEvents(taskId, before ?? undefined, PAGE_SIZE)
      const rows = page.rows || []
      setHistoryCursor(page.next_before ?? null)
      setHasMoreHistory(Boolean(page.next_before))
      // Rows arrive oldest-first within a page; older pages prepend.
      setEventRows((current) => append ? [...rows, ...current] : rows)
      if (append) requestAnimationFrame(() => { if (viewport) viewport.scrollTop += viewport.scrollHeight - previousHeight })
    } catch (error) {
      if (!append) toast.error(error instanceof Error ? error.message : "加载任务对话失败")
    } finally {
      if (append) setHistoryLoading(false)
      else setLoading(false)
    }
  }, [taskId])

  useEffect(() => { void load(null, false) }, [load])

  // 父组件回调放 ref：每次渲染新建的内联函数不该拆掉重连事件流。
  const onContextUsageRef = useRef(onContextUsage)
  const onSubAgentsRef = useRef(onSubAgents)
  const onPendingApprovalsRef = useRef(onPendingApprovals)
  const onSessionTerminalRef = useRef(onSessionTerminal)
  onContextUsageRef.current = onContextUsage
  onSubAgentsRef.current = onSubAgents
  onPendingApprovalsRef.current = onPendingApprovals
  onSessionTerminalRef.current = onSessionTerminal

  // 实时事件流：必须有活跃运行时；存储态任务不应请求 /events（会 409 并重连）。
  useEffect(() => {
    if (!active || !canInteract) {
      clientRef.current?.close()
      clientRef.current = null
      return
    }
    const client = new EditorSessionStreamClient(
      userTaskEventsUrl(taskId),
      (state) => {
        setLiveMessages(state.messages)
        setLiveSubAgents(state.subAgents)
        setPlan(state.plan)
        setRunning(state.running)
        onContextUsageRef.current?.(state.contextUsage)
        onSubAgentsRef.current?.(state.subAgents)
        onPendingApprovalsRef.current?.(state.pendingApprovals)
        setStreamError(state.error)
      },
      () => onSessionTerminalRef.current?.(),
    )
    clientRef.current = client
    client.connect()
    return () => {
      client.close()
      clientRef.current = null
    }
  }, [active, canInteract, taskId])

  // The conversation is the union of the persisted item timeline and the live
  // SSE deltas. Both speak the same normalized item shape, so they concatenate
  // directly — no per-source decoding, no merge dedup, no second history source.
  const replay = useMemo(() => eventRowsToMessages(eventRows), [eventRows])
  const allSubAgents = useMemo(() => {
    // Live sub-agents override persisted ones (they carry fresher content/status);
    // persisted ones fill any id not yet seen live so a refresh keeps the list.
    const map = new Map<string, EditorSessionSubAgent>()
    for (const agent of replay.subAgents) map.set(agent.id, agent)
    for (const agent of liveSubAgents) map.set(agent.id, agent)
    return [...map.values()]
  }, [replay.subAgents, liveSubAgents])
  // Live entries supersede persisted ones with the same id instead of stacking
  // beside them. Both sources describe the same turn: the message the user just
  // sent is appended optimistically *and* recorded server-side, and every live
  // item is persisted as it arrives. Concatenating meant each of those appeared
  // twice the moment history was (re)loaded — most visibly as a duplicated
  // instruction after paging up. Live wins because it is the fresher copy.
  const messages = useMemo(() => {
    const byId = new Map<string, MessageType>()
    for (const message of replay.messages) byId.set(message.id, message)
    for (const message of liveMessages) byId.set(message.id, message)
    return [...byId.values()]
  }, [replay.messages, liveMessages])
  // Surface the merged sub-agent list to the parent (left rail, dialog). Live
  // deltas already drove the prop onSubAgents; mirror the merged list there too
  // so the parent's state stays in sync with what this view renders.
  useEffect(() => {
    onSubAgents?.(allSubAgents)
  }, [allSubAgents, onSubAgents])
  const turnEntries = useMemo(() => messages
    .filter((message) => message.role === "user" && message.type === "user_input")
    .map((message) => ({ id: message.id, content: typeof message.data.content === "string" ? message.data.content : "", createdAt: message.time })), [messages])

  const handleMessageScroll = useCallback((event: React.UIEvent<HTMLDivElement>) => {
    if (event.currentTarget.scrollTop <= 48 && hasMoreHistory && !historyLoading) void load(historyCursor, true)
  }, [hasMoreHistory, historyCursor, historyLoading, load])

  const activeSubAgent = useMemo(() => {
    if (!activeSubAgentId) return null
    return allSubAgents.find((agent) => agent.id === activeSubAgentId) ?? null
  }, [activeSubAgentId, allSubAgents])

  // Follow the tail only while the user is already at the tail. Keying this on
  // `messages.length` alone also fired when older turns were *prepended*, so
  // paging up scrolled straight back to the bottom — fighting the scroll-anchor
  // restore in `load` and making history unreadable. Anchoring on the last id
  // ignores growth at the head, and the near-bottom test keeps a user who has
  // scrolled up from being dragged along by incoming output.
  const lastMessageId = messages.length > 0 ? messages[messages.length - 1].id : ""
  useEffect(() => {
    const container = scrollRef.current?.querySelector<HTMLElement>("[data-radix-scroll-area-viewport]")
    if (!container) return
    const distanceFromBottom = container.scrollHeight - container.scrollTop - container.clientHeight
    if (distanceFromBottom > 160) return
    container.scrollTop = container.scrollHeight
  }, [lastMessageId, running])

  async function send(value: string, pendingAttachments: UserTaskAttachment[] = []) {
    const content = value.trim()
    if ((!content && pendingAttachments.length === 0) || sending) return
    // 没有运行时但有节点：发送首条消息前先懒启动一次，失败则交给 toast 提示并保持 composer 可用。
    if (!hasRuntime && hasNode && onStartRuntime) {
      setStarting(true)
      try {
        await onStartRuntime()
      } catch (error) {
        toast.error(error instanceof Error ? error.message : "启动任务运行时失败")
        return
      } finally {
        setStarting(false)
      }
    }
    setSending(true)
    try {
      const optimistic = content || (pendingAttachments.length === 1 ? `附件：${pendingAttachments[0].filename}` : `发送 ${pendingAttachments.length} 个附件`)
      await sendUserTaskMessage(taskId, content, pendingAttachments)
      // 记在发送成功之后：这一轮确实进了运行时，之后若 agent 侧报错（429 无可用账号、
      // 上游瞬时失败），「重新发送」重发的就是它。发送本身失败的轮次不记录 —— 那种
      // 情况 composer 里的草稿还在，用户直接再点发送即可。
      lastTurnRef.current = { content, attachments: pendingAttachments }
      clientRef.current?.appendUserMessage(optimistic)
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "发送消息失败")
      throw error
    } finally {
      setSending(false)
    }
  }

  /**
   * 重发最近一轮消息。给错误气泡上的「重新发送」用：多数失败（模型无可用账号、
   * 上游瞬时错误）在配置改好后重发原文即可，不需要重建运行时、也不该改写用户原话。
   * 返回 false 让按钮显示失败提示（没有可重发的轮次，或运行时此刻不可交互）。
   */
  const retryLastTurn = useCallback(async (): Promise<boolean> => {
    const last = lastTurnRef.current
    if (!last || sending) return false
    if (!canInteract) return false
    setSending(true)
    try {
      await sendUserTaskMessage(taskId, last.content, last.attachments)
      // 不再补一条用户卡：原话在第一次尝试时就已经在对话里了，重发只是让同一轮再跑
      // 一次。之前每点一次重试就多一条相同的用户输入，把补救动作记成了新指令。
      clientRef.current?.beginTurn()
      return true
    } finally {
      setSending(false)
    }
  }, [canInteract, sending, taskId])

  function uploadAttachment(file: File, onProgress: (percent: number) => void) {
    return uploadUserTaskAttachment(taskId, file, onProgress)
  }

  async function cancelTurn() {
    try {
      await cancelUserTask(taskId)
      setRunning(false)
      toast.success("已请求中断当前回复")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "中断失败")
    }
  }

  /** 压缩上下文：向运行时发 /compact，让模型总结并精简历史。 */
  async function compactContext() {
    setCompactPending(true)
    try {
      await sendUserTaskMessage(taskId, "/compact")
      toast.success("已请求压缩上下文，下一轮生效")
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "压缩上下文失败")
    } finally {
      setCompactPending(false)
    }
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-2">
      <SubagentSideRail
        subAgents={allSubAgents}
        activeSubAgentId={activeSubAgentId}
        onSelect={(id) => onSelectSubAgent?.(id)}
      />
      <SubagentDetailDialog
        subAgent={activeSubAgent}
        open={Boolean(activeSubAgent)}
        onOpenChange={(open) => { if (!open) onSelectSubAgent?.(null) }}
      />
      {streamError && (
        <div className="mx-auto flex w-full max-w-[860px] shrink-0 items-start gap-2 rounded-md border border-red-500/40 bg-red-500/5 px-3 py-1.5 text-xs text-red-600 dark:text-red-400">
          <span className="leading-relaxed">{streamError}</span>
          <button
            type="button"
            className="ml-auto shrink-0 text-red-600/70 hover:text-red-600 dark:text-red-400/70 dark:hover:text-red-400"
            onClick={() => setStreamError(null)}
          >
            关闭
          </button>
        </div>
      )}
      <div ref={scrollRef} className="relative min-h-0 min-w-0 flex-1">
        <ScrollArea className="h-full [&>[data-radix-scroll-area-viewport]>div]:!block" onScrollCapture={handleMessageScroll}>
          <div className="mx-auto flex w-full max-w-[1400px] flex-col gap-1 px-3 pb-24 sm:px-5">
            {loading ? (
              <div className="flex h-40 items-center justify-center"><Spinner /></div>
            ) : messages.length === 0 ? (
              <div className="flex h-40 items-center justify-center px-4">
                {canInteract ? (
                  <span className="text-sm text-muted-foreground">等待首条消息</span>
                ) : blocked ? (
                  // 任务跑不起来时，用户只关心两件事：出了什么问题、我现在能做什么。
                  // 所以固定「标题 → 原因 → 一个按钮」三段，不再堆运行时/派发这类内部词。
                  <div className="flex max-w-lg flex-col items-center gap-2.5 text-center">
                    <div className="text-sm font-medium text-foreground">{blocked.title}</div>
                    {blocked.reason && (
                      <div className="text-xs leading-relaxed text-muted-foreground">{blocked.reason}</div>
                    )}
                    {blocked.onAction && (
                      <button
                        type="button"
                        className="mt-0.5 inline-flex h-8 items-center gap-1 rounded-md border px-3 text-xs font-medium hover:bg-muted hover:text-foreground disabled:opacity-60"
                        disabled={starting}
                        onClick={blocked.onAction}
                      >
                        {starting && <Spinner className="size-3.5" />} {blocked.actionLabel}
                      </button>
                    )}
                  </div>
                ) : (
                  <span className="text-sm text-muted-foreground">该任务还没有对话</span>
                )}
              </div>
            ) : (
              <>
                {historyLoading && (
                  <div className="flex justify-center py-1 text-xs text-muted-foreground"><Spinner className="mr-1.5 size-3" />加载更早轮次…</div>
                )}
                {messages.map((message, index) => (
                  message.type === "system_message" && message.data.toolCallId ? (
                    <SubagentInlineEntry
                      key={message.id}
                      subAgent={allSubAgents.find((a) => a.id === message.data.toolCallId) ?? null}
                      onOpen={() => onSelectSubAgent?.(message.data.toolCallId ?? null)}
                    />
                  ) : (
                    <MessageItem
                      key={message.id}
                      // 只给错误气泡挂重发：它是唯一需要「原文再来一次」的位置，
                      // 且只在真的有可重发轮次时挂，否则 ErrorMessageItem 不渲染按钮。
                      message={message.type === "error_message" && lastTurnRef.current && canInteract
                        ? { ...message, onRetry: retryLastTurn }
                        : message}
                      isLatest={index === messages.length - 1}
                    />
                  )
                ))}
              </>
            )}
            {plan.entries.length > 0 && (
              <PlanStepsBlock plan={plan} streamStatus={running ? "executing" : "finished"} />
            )}
            {running && (
              <div className="flex items-center gap-2 px-2 py-1 text-xs text-muted-foreground">
                <Spinner className="size-3.5" /> 正在生成…
              </div>
            )}
          </div>
        </ScrollArea>
        <TurnNavigator
          entries={turnEntries}
          getScrollContainer={() => scrollRef.current?.querySelector<HTMLElement>("[data-radix-scroll-area-viewport]") || null}
          hasMore={hasMoreHistory}
          loadingMore={historyLoading}
          onLoadOlder={() => load(historyCursor, true)}
        />
      </div>
      {/* 统一输入框：任务通过左右扩展位增加模式、token、压缩和重启能力。 */}
      <div className="pointer-events-none sticky bottom-3 z-10 mx-auto -mt-16 w-full max-w-[860px] px-4">
        <MessageComposer<UserTaskAttachment>
          className="pointer-events-auto"
          value={draft}
          onChange={setDraft}
          onSend={send}
          onStop={() => void cancelTurn()}
          loading={running}
          // 准备期必须禁用：此刻 node_session_id 还没回写，canStart 会是 true，
          // 输入框看起来可用——发出去要么 409，要么触发第二次派发。
          disabled={preparing || (!canInteract && !canStart)}
          placeholder={canInteract
            ? "输入消息，Enter 发送，Shift+Enter 换行"
            : preparing
              ? `正在${runtimeStage?.label || "准备运行环境"}，准备好后即可开始对话`
              : canStart
                ? "输入第一条消息，发送后任务会自动开始"
                : canRestartAfterError
                  ? "任务没能运行起来，请先点上方「重新运行」"
                  : hasRuntime
                    ? "任务已结束，不能再发送消息"
                    : hasNode
                      ? "任务还没开始，请稍后重试"
                      : "任务没有可用的执行节点"}
          uploadFile={uploadAttachment}
          uploadEnabled={canInteract}
          maxFileSize={10 * 1024 * 1024}
          maxFiles={10}
          attachmentName={(attachment) => attachment.filename}
          modelValue={modelLabel?.model || ""}
          modelOptions={(models || []).map((modelId) => ({ value: modelId, label: modelId }))}
          onSwitchModel={(modelId) => void onSwitchModel?.(modelId)}
          leftActions={
            <>
              {totalTokens > 0 && <span className="shrink-0 text-[11px] text-muted-foreground" title="该任务累计消耗 Token">{formatTokens(totalTokens)}</span>}
              <TokenProgressPopover
                inputTokens={ctxSize > 0 ? ctxUsed : totalTokens}
                maxTokens={ctxSize > 0 ? ctxSize : modelMaxTokens}
                onCompact={canInteract ? compactContext : undefined}
                compactPending={compactPending}
                onRestart={onRestartRuntime}
              />
            </>
          }
          beforeModelActions={(
            <>
              <ReasoningEffortMenu value={reasoningEffort || ""} onChange={(effort) => void onSwitchReasoningEffort?.(effort)} />
              {modeOptions && modeOptions.length > 0 ? (
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <button type="button" className="inline-flex h-7 max-w-[150px] shrink-0 items-center gap-1 rounded-full px-2 text-xs text-muted-foreground outline-none hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring/50" title="权限/审批方式，下一轮消息生效">
                      <span className="truncate">{modelLabel?.mode || "默认模式"}</span>
                      <IconChevronDown className="size-3 shrink-0 opacity-60" />
                    </button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="end" side="top" className="min-w-[200px]">
                    <DropdownMenuRadioGroup value={modeOptions.find((option) => option.label === modelLabel?.mode)?.value ?? ""}>
                      {modeOptions.map((option) => <DropdownMenuRadioItem key={option.value || "__default__"} value={option.value} onSelect={() => void onSwitchMode?.(option.value)}>{option.label}</DropdownMenuRadioItem>)}
                    </DropdownMenuRadioGroup>
                  </DropdownMenuContent>
                </DropdownMenu>
              ) : null}
            </>
          )}
        />
      </div>
    </div>
  )
}
