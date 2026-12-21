// Shared panel <-> worker RPC protocol and domain types for Bot Command Center Plus.
// Bot domain types are adapted from the "Bot 指挥台" plugin (data.ts / protocol.ts).
// Review domain types are adapted from the "对话审查看板" plugin (state.ts / protocol.ts).

// ─────────────────────────────────────────────────────────────────────────────
// Bot domain (grouped bots, status, hosts, chats)
// ─────────────────────────────────────────────────────────────────────────────

export type BotStatus = 'working' | 'waiting' | 'idle' | 'paused'

export type OpenTargetType = 'group' | 'bot' | 'chat' | 'project' | 'session'

export interface StatusCounts {
  all: number
  waiting: number
  working: number
  idle: number
  paused: number
}

export interface BotItem {
  id: string
  name: string
  shortName: string
  agent: string
  avatar: string | null
  avatarKey: string | null
  avatarColor: string | null
  avatarUrl?: string | null
  emoji: string
  accentColor: string
  specialty: string
  paused: boolean
  host: string
  hostLabel: string
  isRemote: boolean
  chatsCount: number
  hasHomeChat: boolean
  status: BotStatus
  unread: boolean
  lastActivityAt: number | null
  /** First membership for older clients only. Never use it to route a group chat. */
  groupId: string | null
  /** Parallel arrays of all section IDs and titles, including custom groups. */
  groupIds: string[]
  groupNames: string[]
  /** Bare ID of the unique botHome folder, never an arbitrary child workspace. */
  folderWorkspaceId?: string | null
  hostUnreachable?: boolean
  activeSessionTitle?: string | null
}

export interface BotGroupMemberSession {
  botId: string
  sessionId: string
  host?: string
}

export interface BotGroup {
  id: string
  name: string
  icon: string
  source: 'db' | 'custom'
  botIds: string[]
  bots: BotItem[]
  counts: StatusCounts
  groupId?: string | null
  host?: string
  folder?: string | null
  folderWorkspaceId?: string | null
  memberSessions?: BotGroupMemberSession[]
  canOpenGroupChat?: boolean
  latestPreview?: string | null
  latestAuthor?: string | null
  lastActivityAt?: number | null
}

export interface CustomGroupConfig {
  id: string
  name: string
  icon: string
  botIds: string[]
}

export interface HostNodeInfo {
  id: string
  label: string
  count: number
  isRemote: boolean
  unreachable?: boolean
}

export interface BotChatItem {
  id: string
  title: string
  home: boolean
  closed: boolean
  lastActivityAt: number | null
  lastAsked: string | null
  lastSaid: string | null
}

export interface BotsSnapshot {
  groups: BotGroup[]
  soloBots: BotItem[]
  customGroups: CustomGroupConfig[]
  avatarAssets: Record<string, string>
  hosts: HostNodeInfo[]
  unreachableHosts?: string[]
  counts: StatusCounts
  updatedAt: number
  activeWorkspaceId?: string | null
  /** Only a failed roster read. An empty list and an offline peer are valid results. */
  rosterError?: { code: 'cli_unavailable' | 'read_failed'; message: string }
  warnings: string[]
}

// ─────────────────────────────────────────────────────────────────────────────
// Review domain (live sessions, review buckets, cards)
// ─────────────────────────────────────────────────────────────────────────────

export type RawAgentState = 'working' | 'blocked' | 'waiting' | 'done'
export type ReviewBucket = 'review' | 'working' | 'done' | 'read'

export interface LiveSession {
  id: string
  kind: 'chat' | 'terminal'
  agent: string
  rawState: RawAgentState
  worktreeId: string
  workspace: string
  repo: string
  paneKey: string
  title: string
  lastAssistantMessage: string
  updatedAt: number
  /** Number of live running subagents, background commands, or orchestrated child workers under this session. */
  activeChildCount?: number
  /** True when this session is a dispatched subordinate worker whose coordinator session is still live. */
  hasLiveParent?: boolean
  /** Bot name when this session belongs to an Orca Bot (from worktree ps `bot` / `repo === 'Bots'`). */
  botName?: string
  /** Activity/tab title reported by Orca worktree ps (may differ from conversationName on Bot home chats). */
  activityTitle?: string
  /** Latest prompt text that triggered this session's current/last turn (from worktree ps). */
  prompt?: string
  /** Epoch ms when the current rawState began (from worktree ps `stateStartedAt`). */
  stateStartedAt?: number
  /** Parsed Orca inter-agent mail type when `prompt` starts with `──── From: ... (<type>) ────`. */
  promptMailType?: string
  /** Sender session id parsed from inter-agent mail envelope, if any. */
  promptMailFromSessionId?: string
  /** Supervising Run id parsed from `From: RUN:RUN_... (run:run_...)` mail envelope (only sent to workers). */
  promptMailFromRunId?: string
  /** True when `prompt` starts with Orca's official supervised worker preamble (`Your task ID is: task_...`). */
  isDispatchedWorkerPrompt?: boolean
  /** True when this session is registered as a supervised worker in `orca orchestration worker-list`. */
  isSupervisedWorker?: boolean
  /** True when this session's current turn prompt contains an explicit agent-delegated launch callback/handoff directive. */
  isAgentLaunchedDelegation?: boolean
  /** Target reviewer session id resolved from an agent-launched delegation prompt, if any. */
  delegatedLaunchTargetSessionId?: string
  /** Latest epoch ms when this session sent status/worker_done/answer/merge_ready to another live session or Bot. */
  lastOutgoingAgentReplyAt?: number
  /** True when the latest outgoing agent reply was addressed to a Bot session. */
  lastOutgoingAgentReplyToIsBot?: boolean
  /** Latest epoch ms when another live session or Bot sent question/handoff/directive/dispatch to this session. */
  lastIncomingDelegationAt?: number
  /** Display name of the live Bot or upstream coordinator reviewing this session's delegated turn. */
  delegatedReviewerName?: string
}

export interface ReviewCard {
  id: string
  kind: 'chat' | 'terminal'
  agent: string
  rawState: RawAgentState
  bucket: ReviewBucket
  needsDecision: boolean
  activeChildCount: number
  waitingForChildren: boolean
  delegatedReviewerName?: string
  worktreeId: string
  workspace: string
  repo: string
  paneKey: string
  title: string
  replyPreview: string
  updatedAt: number
  reviewSinceAt: number | null
  completedAt: number | null
  /** Set when the owner marked the card 已阅 (acknowledged but not signed off). */
  readAt?: number | null
}

/** A workspace roll-up produced by `buildCards` (kept for the copied state machine). */
export interface WorkspaceOption {
  name: string
  repo: string
  reviewCount: number
  workingCount: number
}

// ─────────────────────────────────────────────────────────────────────────────
// Plus domain: a「卡」 (card) unifies Bots, Projects and Sessions for the UI.
// ─────────────────────────────────────────────────────────────────────────────

export type CardKind = 'bot' | 'project'

/** A project (an ordinary git worktree whose repo is not `Bots`) rendered as a Bot-like card. */
export interface ProjectItem {
  /** Stable id used by the panel; matches a worktree selector such as `id:...` or the raw worktreeId. */
  id: string
  name: string
  repo: string
  path: string
  branch: string | null
  /** Orca workspace id usable with `workspace.open`, when known. */
  workspaceId: string | null
  hostLabel: string
  isRemote: boolean
  /** git worktree display name → used for grouping all worktrees of the same repo. */
  agentsCount: number
}

/** A per-card roll-up: how many sessions and pending reviews a Bot or Project owns. */
export interface CardStats {
  reviewCount: number
  sessionCount: number
}

export interface ProjectGroup {
  repo: string
  name: string
  items: ProjectItem[]
}

/** Everything the panel draws, in one push payload. */
export interface CommandCenterSnapshot {
  bots: BotsSnapshot
  /** Project cards grouped by repo. */
  projectGroups: ProjectGroup[]
  /** Review cards (three-state machine output) across ALL sessions; panel filters per card. */
  reviewCards: ReviewCard[]
  /** Per-bot review/session stats, keyed by bot name. */
  botStats: Record<string, CardStats>
  /** Per-project review/session stats, keyed by project id. */
  projectStats: Record<string, CardStats>
  /** Every live session grouped by owner key (`bot:<name>` / `project:<id>`). */
  sessionsByOwner: Record<string, SessionListItem[]>
  /** Maps every session id → its owner key (`bot:<name>` / `project:<id>` / `other:<workspace>`). */
  ownerBySessionId: Record<string, string>
  /** Maps a worktree id → its project owner key (`project:<worktreeId>`). */
  ownerByWorktreeId: Record<string, string>
  /** All pending-review items in one flat list (the「所有待审」popup). */
  allReviewCount: number
  focusedWorkspace: string | null
  counts: { review: number; working: number; done: number; read?: number }
  refreshedAt: number
  error: string | null
}

/** A row in the「会话」popup and the「所有待审」popup source list. */
export interface SessionListItem {
  id: string
  kind: 'chat' | 'terminal'
  agent: string
  rawState: RawAgentState
  bucket: ReviewBucket
  needsDecision: boolean
  title: string
  workspace: string
  updatedAt: number
  replyPreview: string
}

// ─────────────────────────────────────────────────────────────────────────────
// RPC inputs / outputs
// ─────────────────────────────────────────────────────────────────────────────

export interface OpenChatInput {
  targetType?: 'bot' | 'chat'
  botName: string
  botId?: string
  host?: string
  chatId?: string
  folderWorkspaceId?: string
}

export interface OpenChatOutput {
  ok: boolean
  targetType?: 'bot' | 'chat'
  chatId?: string
  workspaceId?: string
  code?:
    | 'invalid_target_type'
    | 'group_proxy_session_blocked'
    | 'missing_bot'
    | 'no_active_chat'
    | 'remote_host_unreachable'
    | 'missing_workspace_id'
    | 'workspace_mismatch'
    | 'workspace_open_failed'
    | 'focus_failed'
    | 'open_failed'
  message?: string
}

export interface OpenGroupChatInput {
  targetType?: 'group'
  groupId: string
  groupName?: string
  host?: string
  folderWorkspaceId?: string
}

export interface OpenGroupChatOutput {
  ok: boolean
  targetType: 'group'
  groupId?: string
  workspaceId?: string
  code?:
    | 'invalid_target_type'
    | 'missing_group_id'
    | 'group_proxy_session_blocked'
    | 'custom_group_not_chat'
    | 'missing_workspace_id'
    | 'workspace_open_failed'
    | 'group_open_unsupported'
  message?: string
}

export interface ListChatsInput {
  botName: string
  host?: string
  includeAll?: boolean
}

export interface ListChatsOutput {
  ok: boolean
  chats: BotChatItem[]
  message?: string
}

/** Jump to a Bot's main workspace or a Project's main workspace (the「跳转」button). */
export interface JumpInput {
  kind: CardKind
  /** Bot name or project id, depending on kind. */
  id: string
  host?: string
  /** Optional explicit workspace id for a project (bypasses lookup). */
  workspaceId?: string
}

export interface ActionResult {
  ok: boolean
  message?: string
  snapshot?: CommandCenterSnapshot
}

/** `plus.jump` input: `bot` takes the Bot NAME, `project` takes the worktree id. */
export type PlusJumpInput = JumpInput
/** What the HTML panel consumes: the merged snapshot (it also carries `bots`). */
export type PlusSnapshot = CommandCenterSnapshot
export type PlusActionResult = ActionResult

/** Kept from the original plugin so `bots.saveCustomGroups` has the same answer shape. */
export interface SaveCustomGroupsOutput {
  ok: boolean
  snapshot: BotsSnapshot
}

/** The original plugin's float window is not shipped here; the shape stays for the copied panel. */
export interface OpenFloatWindowOutput {
  ok: boolean
  via?: 'control' | 'open'
  appPath?: string
  message?: string
}

export interface ReplyDetailResult {
  ok: boolean
  text: string
  error?: string
}

declare module 'orca' {
  interface PluginRequests {
    /**
     * The ORIGINAL「Bot 指挥台」RPC surface, kept byte-for-byte so the copied HTML panel keeps
     * working unchanged. `bots.*` and `plus.*` read the same cached snapshot.
     */
    'bots.snapshot': { input: { force?: boolean } | undefined; output: BotsSnapshot }
    'bots.openChat': { input: OpenChatInput; output: OpenChatOutput }
    'bots.openGroupChat': { input: OpenGroupChatInput; output: OpenGroupChatOutput }
    'bots.listChats': { input: ListChatsInput; output: ListChatsOutput }
    'bots.saveCustomGroups': { input: { groups: CustomGroupConfig[] }; output: SaveCustomGroupsOutput }
    /** The optional macOS float window is not shipped with this plugin. */
    'bots.floatWindowStatus': { input: undefined; output: { connected: boolean } }
    'bots.openFloatWindow': { input: undefined; output: OpenFloatWindowOutput }

    /** NEW: the merged snapshot (bots + project cards + review cards + per-card numbers). */
    'plus.snapshot': { input: { force?: boolean } | undefined; output: PlusSnapshot }
    /** NEW: the「跳转」button — opens a Bot's home workspace or a Project's workspace. */
    'plus.jump': { input: PlusJumpInput; output: PlusActionResult }
    /** NEW:「待审查」numbers /「所有待审」 — confirm a review card done. */
    'plus.card.complete': { input: { id: string }; output: PlusActionResult }
    /** NEW: mark a review card 已阅 (acknowledged, still recoverable). */
    'plus.card.markRead': { input: { id: string }; output: PlusActionResult }
    /** NEW: move a 已阅 card back to 待审查. */
    'plus.card.unread': { input: { id: string }; output: PlusActionResult }
    /** NEW:「看全文」 — the session's full last assistant reply. */
    'plus.card.detail': { input: { id: string }; output: ReplyDetailResult }
    /** NEW:「原地回复」 — send a reply to the session in place. */
    'plus.card.reply': { input: { id: string; text: string }; output: PlusActionResult }
    /** NEW: session rows「查看」 — focus the exact session (same as cc.card.open in v1). */
    'plus.card.open': { input: { id: string }; output: PlusActionResult }
  }

  interface PluginPanelEvents {
    /** Same-named event as the original plugin: the Bot roster/grouping changed. */
    'bots.updated': BotsSnapshot
    'bots.floatWindowChanged': { connected: boolean }
    /** NEW: the merged snapshot changed (bots + projects + reviews). Carries `bots` too. */
    'plus.updated': PlusSnapshot
  }
}
