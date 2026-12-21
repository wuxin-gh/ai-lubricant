// Local Orca CLI adapter for reading live sessions across all workspaces,
// switching directly into a specific native chat tab or terminal, reading full last reply, and sending quick replies.
import { execFile } from 'node:child_process'
import { existsSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import type { LiveSession, RawAgentState } from './protocol'

export interface FocusNativeChatOptions {
  initialDelayMs?: number
}

export interface OrcaCliAdapter {
  /** Reads every live session (enriched with orchestration hierarchy) plus the raw `worktree ps` page. */
  loadSessions(): Promise<{ sessions: LiveSession[]; worktrees: RawPsWorktree[] }>
  /** Reads only the raw `worktree ps` page (cheap fallback for project listing). */
  listWorktrees(): Promise<RawPsWorktree[]>
  focusSession(session: LiveSession): Promise<{ ok: boolean; message?: string }>
  focusBotChat(botName: string, sessionId: string): Promise<{ ok: boolean; error?: string }>
  focusNativeChatTab(
    title: string,
    options?: FocusNativeChatOptions
  ): Promise<{ ok: boolean; via?: 'tab' | 'sidebar'; error?: string }>
  sendReply(session: LiveSession, text: string): Promise<{ ok: boolean; message?: string }>
  readLatestReply(sessionId: string): Promise<{ ok: boolean; text: string; error?: string }>
}

/** Raw `worktree ps` agent/worktree shapes, re-exported for the worker's project grouping. */

const ORCA_BUNDLE_ID = 'com.stablyai.orca'

function resolveOrcaExecutable(): string {
  const fromEnv = process.env.ORCA_CLI_COMMAND
  if (fromEnv && existsSync(fromEnv)) return fromEnv

  const candidates: string[] = []
  const resourcesPath = (process as unknown as { resourcesPath?: string }).resourcesPath
  if (resourcesPath) {
    candidates.push(path.join(resourcesPath, 'bin', process.platform === 'win32' ? 'orca.exe' : 'orca'))
  }
  if (process.platform === 'darwin') {
    candidates.push('/Applications/Orca.app/Contents/Resources/bin/orca')
  }
  candidates.push('/usr/local/bin/orca', '/opt/homebrew/bin/orca')

  for (const cand of candidates) {
    if (existsSync(cand)) return cand
  }
  return process.platform === 'linux' ? 'orca-ide' : 'orca'
}

/** Strip structured-session caller tokens so plugin worker CLI calls act as normal local host calls. */
function cleanCliEnv(): Record<string, string | undefined> {
  const env: Record<string, string | undefined> = { ...process.env }
  delete env.ORCA_STRUCTURED_SESSION
  delete env.ORCA_SHARED_TOOL_PROCESS_PROVIDER
  delete env.ORCA_AGENT_SESSION_TOOL_TOKEN
  return env
}

function runOrcaJson(
  args: string[],
  timeoutMs = 15000,
  cwd?: string
): Promise<{ ok: boolean; result?: unknown; error?: string }> {
  const exe = resolveOrcaExecutable()
  return new Promise((resolve) => {
    execFile(
      exe,
      args,
      { cwd: cwd ?? tmpdir(), timeout: timeoutMs, maxBuffer: 32 * 1024 * 1024, env: cleanCliEnv() },
      (err, stdout, stderr) => {
        if (stdout && stdout.trim()) {
          try {
            const parsed = JSON.parse(stdout) as { ok?: boolean; result?: unknown; error?: { message?: string } }
            if (parsed && typeof parsed === 'object') {
              if (parsed.ok === false) {
                resolve({ ok: false, error: parsed.error?.message || stderr.trim() || 'Orca 命令执行失败' })
                return
              }
              resolve({ ok: true, result: parsed.result })
              return
            }
          } catch {
            // Fall through to error handling.
          }
        }
        if (err) {
          resolve({ ok: false, error: stderr.trim() || err.message || '无法连接 Orca 运行时' })
          return
        }
        resolve({ ok: true, result: null })
      }
    )
  })
}

function normalizeState(raw: unknown): RawAgentState {
  if (raw === 'working' || raw === 'blocked' || raw === 'waiting' || raw === 'done') return raw
  return 'done'
}

export function bareSessionId(id: string | null | undefined): string {
  return (id || '')
    .replace(/^chat:/i, '')
    .replace(/^orca_session_id:/i, '')
    .trim()
    .toLowerCase()
}

export function formatSessionRef(sessionId: string): string {
  const bare = sessionId.replace(/^chat:/i, '').replace(/^orca_session_id:/i, '').trim()
  return `orca_session_id:${bare}`
}

/** Extracts `<orcaSessionId>` from a structured pane key (`structured-agent-session-<uuid>:<convId>`). */
export function extractSessionIdFromPaneKey(paneKey: string | null | undefined): string {
  const m = (paneKey || '').trim().match(/^structured-agent-session-([a-f0-9-]+)(?::|$)/i)
  return m ? m[1].toLowerCase() : ''
}

/** Detects `orca computer click` refusing a chat tab/row whose long title ends with an ellipsis (`…`). */
export function shouldRetryClickWithRestoreWindow(error: string | null | undefined): boolean {
  return Boolean(error && /(?:ellipsis|--restore-window)/i.test(error))
}

/** Detects transient/unclickable AX element errors where another candidate or subsequent retry should be attempted. */
export function shouldFallbackToNextClickCandidate(error: string | null | undefined): boolean {
  return Boolean(error && /(?:no clickable frame|not clickable|offscreen|zero[- ]size|stale element)/i.test(error))
}

function escapeRegExp(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

/**
 * Pure parser: returns all candidate clickable Orca UI elements for a native chat in strict priority order:
 * 1. Top tab bar `sortable` exact title match (`<title> 关闭选项卡|Close tab` or `<title>, 主聊天|Home Chat`)
 * 2. Top tab bar `sortable` fallback/ellipsized prefix (12 or 8 chars) or plain sortable tab
 * 3. Left sidebar `outline row` under the agent list matching `<title> - `, bare `<title>`, or short prefix
 * Never matches right-sidebar panel cards or conversation transcript text.
 */
export function findChatElementsInTree(
  treeText: string,
  title: string
): { index: number; via: 'tab' | 'sidebar' }[] {
  const cleanTitle = (title || '').trim()
  if (!cleanTitle || !treeText) return []

  const lines = treeText.split(/\r?\n/)
  const escaped = escapeRegExp(cleanTitle)
  const closePattern = new RegExp(`(?:关闭选项卡|Close tab)\\s+${escaped}\\s*$`, 'i')
  const tabPrefixPattern = new RegExp(`(?:^|\\s)${escaped}\\s+(?:关闭选项卡|Close tab)(?:\\s|$)`, 'i')
  const homeTabPattern = new RegExp(`(?:^|\\s)${escaped},\\s*(?:主聊天|Home Chat)`, 'i')
  const sidebarPattern = new RegExp(`(?:^|\\s|Text:\\s*)${escaped}\\s+-\\s+`)
  const sidebarBarePattern = new RegExp(`(?:^|\\s|Text:\\s*)${escaped}(?:\\s|$|,)`)

  // Support Orca UI ellipsizing long titles in crowded tab bars or narrow sidebars.
  const shortPrefix12 = cleanTitle.length > 14 ? cleanTitle.slice(0, 12) : ''
  const shortPrefix8 = cleanTitle.length > 10 ? cleanTitle.slice(0, 8) : ''
  const escapedShort12 = shortPrefix12 ? escapeRegExp(shortPrefix12) : ''
  const escapedShort8 = shortPrefix8 ? escapeRegExp(shortPrefix8) : ''
  const shortSidebarPattern12 = escapedShort12
    ? new RegExp(`(?:^|\\s|Text:\\s*)${escapedShort12}[^\\n]*?(?:…|\\.\\.\\.)?\\s+-\\s+`)
    : null
  const shortSidebarPattern8 = escapedShort8
    ? new RegExp(`(?:^|\\s|Text:\\s*)${escapedShort8}[^\\n]*?(?:…|\\.\\.\\.)?\\s+-\\s+`)
    : null
  const shortSidebarBarePattern8 = escapedShort8
    ? new RegExp(`(?:^|\\s|Text:\\s*)${escapedShort8}[^\\n]*?(?:…|\\.\\.\\.)(?:\\s|$|,)`)
    : null

  const exactTabs: number[] = []
  const fallbackTabs: number[] = []
  const shortTabs12: number[] = []
  const shortTabs8: number[] = []
  const plainTabs: number[] = []
  const sidebarMatches: number[] = []
  const sidebarBareMatches: number[] = []
  const shortSidebarMatches12: number[] = []
  const shortSidebarMatches8: number[] = []
  const shortSidebarBareMatches8: number[] = []

  for (const line of lines) {
    const tabMatch = line.match(/^\s*(\d+)\s+sortable\s+(.+)$/)
    if (tabMatch) {
      const idx = Number(tabMatch[1])
      const label = tabMatch[2]
      if (closePattern.test(label) || tabPrefixPattern.test(label) || homeTabPattern.test(label)) {
        exactTabs.push(idx)
        continue
      }
      const isTabChrome = /(关闭选项卡|Close tab|主聊天|Home Chat)/i.test(label)
      if (label.includes(cleanTitle) && isTabChrome) {
        fallbackTabs.push(idx)
      } else if (shortPrefix12 && label.includes(shortPrefix12) && isTabChrome) {
        shortTabs12.push(idx)
      } else if (shortPrefix8 && label.includes(shortPrefix8) && isTabChrome) {
        shortTabs8.push(idx)
      } else if (
        label.trim() === cleanTitle ||
        label.trim().startsWith(`${cleanTitle} `) ||
        label.includes(` ${cleanTitle}`)
      ) {
        plainTabs.push(idx)
      }
      continue
    }

    const rowMatch = line.match(/^\s*(\d+)\s+outline row\s+(.+)$/)
    if (rowMatch) {
      const idx = Number(rowMatch[1])
      const label = rowMatch[2]
      if (sidebarPattern.test(label)) {
        sidebarMatches.push(idx)
      } else if (sidebarBarePattern.test(label)) {
        sidebarBareMatches.push(idx)
      } else if (shortSidebarPattern12 && shortSidebarPattern12.test(label)) {
        shortSidebarMatches12.push(idx)
      } else if (shortSidebarPattern8 && shortSidebarPattern8.test(label)) {
        shortSidebarMatches8.push(idx)
      } else if (shortSidebarBarePattern8 && shortSidebarBarePattern8.test(label)) {
        shortSidebarBareMatches8.push(idx)
      }
    }
  }

  const ordered: { index: number; via: 'tab' | 'sidebar' }[] = []
  const seen = new Set<number>()
  const pushAll = (ids: number[], via: 'tab' | 'sidebar'): void => {
    for (const id of ids) {
      if (seen.has(id)) continue
      seen.add(id)
      ordered.push({ index: id, via })
    }
  }

  pushAll(exactTabs, 'tab')
  pushAll(fallbackTabs, 'tab')
  pushAll(shortTabs12, 'tab')
  pushAll(shortTabs8, 'tab')
  pushAll(plainTabs, 'tab')
  pushAll(sidebarMatches, 'sidebar')
  pushAll(sidebarBareMatches, 'sidebar')
  pushAll(shortSidebarMatches12, 'sidebar')
  pushAll(shortSidebarMatches8, 'sidebar')
  pushAll(shortSidebarBareMatches8, 'sidebar')
  return ordered
}

export function findChatElementInTree(
  treeText: string,
  title: string
): { index: number; via: 'tab' | 'sidebar' } | null {
  return findChatElementsInTree(treeText, title)[0] ?? null
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

type RawAgentRow = {
  orcaSessionId?: string
  kind?: string
  agent?: string
  state?: string
  worktreeId?: string
  workspace?: string
  repo?: string
  paneKey?: string
  title?: string | null
  lastAssistantMessage?: string | null
  updatedAt?: number | null
}

type RawTerminalRow = {
  handle?: string
  tabId?: string
  leafId?: string
}

type RawPsChild = {
  state?: string
  membership?: string
}

export type RawPsAgent = {
  orcaSessionId?: string
  paneKey?: string
  parentPaneKey?: string | null
  state?: string
  prompt?: string | null
  stateStartedAt?: number | null
  children?: RawPsChild[]
  activity?: { title?: string | null } | null
}

export type RawPsWorktree = {
  repo?: string | null
  bot?: string | null
  botHome?: boolean | null
  displayName?: string | null
  worktreeId?: string | null
  workspaceKind?: string | null
  isArchived?: boolean | null
  hostId?: string | null
  sourceHost?: string | null
  path?: string | null
  branch?: string | null
  lastActivityAt?: number | null
  unread?: boolean | null
  agents?: RawPsAgent[]
}

export type RawInboxMessage = {
  id?: string
  type?: string
  from_handle?: string | null
  to_handle?: string | null
  thread_id?: string | null
  sender_pane_key?: string | null
  read?: number | boolean | null
  created_at?: string | null
}

export type RawWorkerRow = {
  dispatchId?: string | null
  taskId?: string | null
  runId?: string | null
  workerState?: string | null
  state?: string | null
  dispatchStatus?: string | null
  agentTerminalHandle?: string | null
  terminal?: string | null
  resource?: {
    terminalHandle?: string | null
    endpointIncarnation?: string | null
    originDispatchId?: string | null
    ownerDispatchId?: string | null
    priorOwnerDispatchIds?: string[] | null
  } | null
}

export type RawRunRow = {
  id?: string | null
  objective?: string | null
  coordinator_handle?: string | null
}

export interface ParsedInterAgentPrompt {
  mailType: string
  fromSessionId?: string
  fromBotName?: string
  fromRunId?: string
  fromStructWorkerHandle?: string
  fromDispatchHandle?: string
  fromHandleRaw: string
}

export interface ParsedDelegatedLaunchPrompt {
  targetHandle?: string
  replyMessageId?: string
}

/**
 * Parses Orca's native inter-agent mail delivery envelope in `worktree ps` prompt text, e.g.:
 * - `──── From: ORCA_SESSION_ID:5A3B... (orca_session_id:5a3b...) (status) ──── ...`
 * - `──── From: STRUCTWORKER_DE85... (structworker_de85...) (worker_done) ──── ...`
 * - `──── From: RUN:RUN_B2F79DB7D5D4 (run:run_b2f79db7d5d4) (status) ──── ...`
 */
export function parseInterAgentPrompt(prompt: string): ParsedInterAgentPrompt | null {
  const text = (prompt || '').trimStart()
  const m = text.match(/^─{2,}\s*From:\s*(.+?)\s*\(([a-zA-Z0-9_-]+)\)\s*─{2,}/)
  if (!m) return null
  const fromPart = m[1].trim()
  const mailType = m[2].trim().toLowerCase()
  const sidMatch = fromPart.match(/orca_session_id:([a-f0-9-]+)/i)
  const botMatch = fromPart.match(/bot:([^)\r\n]+)/i)
  const runMatch = fromPart.match(/run:(run_[a-z0-9_-]+)/i)
  const swMatch = fromPart.match(/(structworker_[a-f0-9-]+)/i)
  const dispMatch = fromPart.match(/(dispatch:[a-z0-9_-]+)/i)
  return {
    mailType,
    fromSessionId: sidMatch ? sidMatch[1].toLowerCase() : undefined,
    fromBotName: botMatch ? botMatch[1].trim() : undefined,
    fromRunId: runMatch ? runMatch[1].toLowerCase() : undefined,
    fromStructWorkerHandle: swMatch ? swMatch[1].toLowerCase() : undefined,
    fromDispatchHandle: dispMatch ? dispMatch[1].toLowerCase() : undefined,
    fromHandleRaw: fromPart
  }
}

/** Detects Orca's official supervised worker launch preamble (survives Orca restarts after parentPaneKey clears). */
export function isOrcaWorkerPreamble(prompt: string): boolean {
  return /^You are working inside Orca, a multi-agent IDE\.\s*Your task ID is:\s*task_/i.test((prompt || '').trimStart())
}

/**
 * Detects an explicit agent-launched delegation prompt (started via `orca agent launch` without a mail envelope)
 * that instructs the launched session to report results back to a specific upstream Bot/coordinator handle.
 */
export function parseDelegatedLaunchPrompt(prompt: string): ParsedDelegatedLaunchPrompt | null {
  const text = (prompt || '').trim()
  if (!text) return null

  const lines = text.split(/\r?\n/)
  for (const line of lines) {
    if (/orchestration\s+send\b/i.test(line)) {
      const hasReportType = /--type(?:=|\s+)["']?(?:status|worker_done|answer|merge_ready)\b/i.test(line)
      const toMatch = line.match(
        /--to(?:=|\s+)["']?((?:chat:)?orca_session_id:[a-f0-9-]{8,}|bot:[^\s"'`]+|structworker_[a-f0-9-]{8,}|dispatch:[a-z0-9_-]+|run:run_[a-z0-9_-]+)["']?/i
      )
      if (hasReportType && toMatch) {
        return { targetHandle: toMatch[1].trim() }
      }
    }
    if (/orchestration\s+reply\b/i.test(line)) {
      const idMatch = line.match(/--id(?:=|\s+)["']?(msg_[a-z0-9_]+)["']?/i)
      if (idMatch) {
        return { replyMessageId: idMatch[1].trim() }
      }
    }
  }

  if (/任务式指挥单/.test(text)) {
    const senderMatch = text.match(
      /发起方[^\r\n]*?((?:chat:)?orca_session_id:[a-f0-9-]{8,}|bot:[^\s"'`）)]+|structworker_[a-f0-9-]{8,})/i
    )
    if (senderMatch) {
      return { targetHandle: senderMatch[1].trim() }
    }
  }

  return null
}

function normalizeWhitespace(text: string): string {
  return (text || '').replace(/\s+/g, ' ').trim()
}

function parseIsoMs(iso: string | null | undefined): number {
  if (!iso) return 0
  const ms = Date.parse(iso)
  return Number.isFinite(ms) ? ms : 0
}

function isChildActive(child: RawPsChild): boolean {
  const st = (child.state || '').toLowerCase()
  const mem = (child.membership || '').toLowerCase()
  if (mem === 'completed' || mem === 'exited' || mem === 'stopped') return false
  return (
    st === 'working' ||
    st === 'running' ||
    st === 'queued' ||
    st === 'starting' ||
    st === 'blocked' ||
    st === 'waiting' ||
    st === 'pending' ||
    st === 'active'
  )
}

const DELEGATION_REQUEST_TYPES = new Set(['question', 'handoff', 'directive', 'dispatch'])
const AGENT_REPLY_TYPES = new Set(['status', 'worker_done', 'answer', 'merge_ready'])
const UNREAD_DELEGATION_WINDOW_MS = 2 * 60 * 1000

function isDynamicOrchestrationHandle(handle: string): boolean {
  const lower = handle.trim().toLowerCase()
  return lower.startsWith('structworker_') || lower.startsWith('dispatch:') || lower.startsWith('run:')
}

function normalizeDispatchHandle(id: string | null | undefined): string {
  const clean = (id || '').trim().toLowerCase()
  if (!clean) return ''
  return clean.startsWith('dispatch:') ? clean : `dispatch:${clean}`
}

function extractIncarnationSessionId(incarnation: string | null | undefined): string {
  const m = (incarnation || '').trim().match(/^structured:([a-f0-9-]+)$/i)
  return m ? m[1].toLowerCase() : ''
}

/**
 * Enriches live sessions with `activeChildCount`, `hasLiveParent`, `isSupervisedWorker`, `isAgentLaunchedDelegation`,
 * `botName`, `activityTitle`, prompt mail envelope metadata, and inter-agent delegation timestamps from
 * `worktree ps` + `orchestration inbox` + `orchestration worker-list` + `orchestration run-list`:
 * - Normalizes all session IDs (`bareSessionId`) and structured pane keys (`structured-agent-session-<uuid>:<convId>`)
 * - Resolves `orca_session_id:`, `chat:orca_session_id:`, `bot:`, `run:<run_id>`, `structworker_<uuid>`, AND `dispatch:<id>` handles
 * - Preserves coordinator -> subordinate direction so coordinators answering/steering workers never invert hierarchy
 * - Propagates active child/delegated-peer counts across arbitrary multi-hop chains (`Bot -> Sub-Coord -> Worker`)
 * - Detects `agent launch` delegated sessions with explicit report-back instructions before completion
 */
export function applyWorktreeHierarchy(
  sessions: LiveSession[],
  worktrees: readonly RawPsWorktree[],
  inboxMessages: readonly RawInboxMessage[] = [],
  nowMs = Date.now(),
  workers: readonly RawWorkerRow[] = [],
  runs: readonly RawRunRow[] = [],
  launchDelegationsBySessionId: ReadonlyMap<string, ParsedDelegatedLaunchPrompt> = new Map()
): LiveSession[] {
  const psByPane = new Map<string, RawPsAgent>()
  const psBySessionId = new Map<string, RawPsAgent>()
  const botByPane = new Map<string, string>()
  const botBySessionId = new Map<string, string>()

  for (const w of worktrees) {
    const worktreeBot = (w.bot || '').trim() || (w.repo === 'Bots' ? (w.displayName || '').trim() : '')
    for (const a of w.agents ?? []) {
      if (a.paneKey) {
        psByPane.set(a.paneKey, a)
        if (worktreeBot) botByPane.set(a.paneKey, worktreeBot)
      }
      const aid = bareSessionId(a.orcaSessionId)
      if (aid) {
        psBySessionId.set(aid, a)
        if (worktreeBot) botBySessionId.set(aid, worktreeBot)
      }
    }
  }

  const livePaneKeys = new Set<string>()
  const sessionById = new Map<string, LiveSession>()
  const sessionByPane = new Map<string, LiveSession>()
  const sessionsByBotName = new Map<string, LiveSession[]>()
  const resolvedBotById = new Map<string, string>()

  for (const s of sessions) {
    const sid = bareSessionId(s.id)
    const ps = (s.paneKey ? psByPane.get(s.paneKey) : undefined) ?? psBySessionId.get(sid)
    const paneKey = s.paneKey || ps?.paneKey || ''
    const botName =
      (paneKey ? botByPane.get(paneKey) : undefined) ??
      botBySessionId.get(sid) ??
      (s.repo === 'Bots' ? s.workspace : undefined)
    if (paneKey) {
      livePaneKeys.add(paneKey)
      sessionByPane.set(paneKey, s)
    }
    sessionById.set(sid, s)
    if (botName) {
      resolvedBotById.set(sid, botName)
      const key = botName.toLowerCase()
      const list = sessionsByBotName.get(key) ?? []
      list.push(s)
      sessionsByBotName.set(key, list)
    }
  }

  const sessionFromPaneKey = (paneKey: string | null | undefined): LiveSession | undefined => {
    if (!paneKey) return undefined
    const exact = sessionByPane.get(paneKey)
    if (exact) return exact
    const extractedId = extractSessionIdFromPaneKey(paneKey)
    return extractedId ? sessionById.get(extractedId) : undefined
  }

  // Pick a Bot's Home Chat when a handle only specifies `bot:<name>` without an explicit chat/session id.
  const resolveBotHome = (botName: string): LiveSession | undefined => {
    const list = sessionsByBotName.get(botName.trim().toLowerCase())
    if (!list || list.length === 0) return undefined
    if (list.length === 1) return list[0]
    return (
      list.find((s) => s.title.trim().toLowerCase() === botName.trim().toLowerCase()) ??
      list.find((s) => /主聊天|Home Chat/i.test(s.title)) ??
      list[0]
    )
  }

  // Parse prompt envelopes for every live session up front (used in handle inference and parent graph).
  const parsedPromptById = new Map<string, ParsedInterAgentPrompt | null>()
  for (const s of sessions) {
    const sid = bareSessionId(s.id)
    const ps = (s.paneKey ? psByPane.get(s.paneKey) : undefined) ?? psBySessionId.get(sid)
    const prompt = (ps?.prompt ?? s.prompt ?? '').trim()
    parsedPromptById.set(sid, prompt ? parseInterAgentPrompt(prompt) : null)
  }

  const msgById = new Map<string, RawInboxMessage>()
  for (const m of inboxMessages) {
    if (m.id) msgById.set(m.id, m)
  }

  const resolveBaseHandle = (handle: string | null | undefined): LiveSession | undefined => {
    if (!handle) return undefined
    const clean = handle.trim()
    const sidMatch = clean.match(/^(?:chat:)?orca_session_id:([a-f0-9-]+)$/i)
    if (sidMatch) return sessionById.get(sidMatch[1].toLowerCase())
    const botMatch = clean.match(/^bot:(.+)$/i)
    if (botMatch) return resolveBotHome(botMatch[1])
    return undefined
  }

  // Unified dynamic handle map for `structworker_<uuid>`, `dispatch:<id>`, and `run:<run_id>`.
  const handleToSession = new Map<string, LiveSession>()
  const supervisedWorkerIds = new Set<string>()
  const workerRunIdsBySession = new Map<string, Set<string>>()

  const registerHandle = (handle: string | null | undefined, target: LiveSession | undefined): boolean => {
    if (!handle || !target) return false
    const key = handle.trim().toLowerCase()
    if (!key || !isDynamicOrchestrationHandle(key)) return false
    if (handleToSession.has(key)) return false
    handleToSession.set(key, target)
    return true
  }

  const registerWorkerSession = (w: RawWorkerRow, target: LiveSession): boolean => {
    let added = false
    const sid = bareSessionId(target.id)
    supervisedWorkerIds.add(sid)
    if (w.runId) {
      const runKey = w.runId.trim().toLowerCase()
      if (runKey) {
        let set = workerRunIdsBySession.get(sid)
        if (!set) {
          set = new Set<string>()
          workerRunIdsBySession.set(sid, set)
        }
        set.add(runKey)
      }
    }
    const termHandles = [w.agentTerminalHandle, w.resource?.terminalHandle, w.terminal]
    for (const th of termHandles) {
      if (registerHandle(th, target)) added = true
    }
    const dispatchIds = [
      w.dispatchId,
      w.resource?.originDispatchId,
      w.resource?.ownerDispatchId,
      ...(w.resource?.priorOwnerDispatchIds ?? [])
    ]
    for (const did of dispatchIds) {
      const dh = normalizeDispatchHandle(did)
      if (dh && registerHandle(dh, target)) added = true
    }
    return added
  }

  const resolveHandle = (handle: string | null | undefined): LiveSession | undefined => {
    const base = resolveBaseHandle(handle)
    if (base) return base
    if (!handle) return undefined
    return handleToSession.get(handle.trim().toLowerCase())
  }

  // Pass 1: Bind `structworker_*` and `dispatch:*` directly from `worker-list --full` (`endpointIncarnation`).
  for (const w of workers) {
    const incSid = extractIncarnationSessionId(w.resource?.endpointIncarnation)
    const target = incSid ? sessionById.get(incSid) : undefined
    if (target) registerWorkerSession(w, target)
  }

  // Pass 2: Bind `structworker_*`, `dispatch:*`, and `run:*` from `inbox` `sender_pane_key` (handles rotated conv suffixes).
  for (const m of inboxMessages) {
    const sender = sessionFromPaneKey(m.sender_pane_key)
    if (sender && m.from_handle) {
      registerHandle(m.from_handle, sender)
    }
  }

  // Pass 3: Fixpoint propagation across `run-list`, `inbox` `thread_id`, `worker-list`, and `worker_done` prompt -> `run:`.
  for (let pass = 0; pass < 3; pass += 1) {
    let changed = false

    // 3a. Re-bind workers whose `structworker_*` handle was resolved via `sender_pane_key` or `thread_id`.
    for (const w of workers) {
      const known =
        resolveHandle(w.agentTerminalHandle) ??
        resolveHandle(w.resource?.terminalHandle) ??
        resolveHandle(w.terminal) ??
        resolveHandle(normalizeDispatchHandle(w.dispatchId))
      if (known && registerWorkerSession(w, known)) changed = true
    }

    // 3b. Map `run:<id>` -> coordinator session from `run-list --full` (`coordinator_handle`).
    for (const r of runs) {
      const runId = (r.id || '').trim().toLowerCase()
      if (!runId || !r.coordinator_handle) continue
      const coord = resolveHandle(r.coordinator_handle)
      const runHandle = runId.startsWith('run:') ? runId : `run:${runId}`
      if (coord && registerHandle(runHandle, coord)) changed = true
    }

    // 3c. Propagate dynamic handles through `thread_id` replies in both directions.
    for (const m of inboxMessages) {
      if (!m.thread_id) continue
      const orig = msgById.get(m.thread_id)
      if (!orig) continue
      const responder = resolveHandle(m.from_handle) ?? sessionFromPaneKey(m.sender_pane_key)
      if (responder && orig.to_handle && registerHandle(orig.to_handle, responder)) {
        changed = true
      }
      const origTarget = resolveHandle(orig.to_handle)
      if (origTarget && m.from_handle && registerHandle(m.from_handle, origTarget)) {
        changed = true
      }
    }

    // 3d. Infer `run:<id>` from a live session whose latest prompt is a `worker_done` from `structworker_*` / `dispatch:*`.
    for (const s of sessions) {
      const parsed = parsedPromptById.get(bareSessionId(s.id))
      if (!parsed || parsed.mailType !== 'worker_done') continue
      const senderHandle = parsed.fromStructWorkerHandle || parsed.fromDispatchHandle
      if (!senderHandle) continue
      for (const m of inboxMessages) {
        if ((m.type || '').toLowerCase() !== 'worker_done') continue
        if ((m.from_handle || '').trim().toLowerCase() !== senderHandle) continue
        const toHandle = (m.to_handle || '').trim().toLowerCase()
        if (toHandle.startsWith('run:') && registerHandle(toHandle, s)) {
          changed = true
        }
      }
    }

    if (!changed) break
  }

  const labelForSession = (target: LiveSession | undefined): string | undefined => {
    if (!target) return undefined
    return resolvedBotById.get(bareSessionId(target.id)) || target.title || target.workspace || undefined
  }

  // Build parentPaneKey ancestry helper so coordinator <-> subordinate direction is always respected.
  const isParentPaneDescendant = (childId: string, ancestorId: string): boolean => {
    const child = sessionById.get(childId)
    const anc = sessionById.get(ancestorId)
    if (!child || !anc) return false
    const ancPane = anc.paneKey || psBySessionId.get(ancestorId)?.paneKey || ''
    const visited = new Set<string>()
    let cur: string | null = (child.paneKey ? psByPane.get(child.paneKey) : psBySessionId.get(childId))?.parentPaneKey || null
    while (cur && !visited.has(cur)) {
      if ((ancPane && cur === ancPane) || extractSessionIdFromPaneKey(cur) === ancestorId) return true
      visited.add(cur)
      const nextPs = psByPane.get(cur) ?? (extractSessionIdFromPaneKey(cur) ? psBySessionId.get(extractSessionIdFromPaneKey(cur)) : undefined)
      cur = nextPs?.parentPaneKey || null
    }
    return false
  }

  // Link supervised workers to their live Run coordinator (authoritative even when `parentPaneKey` is null).
  const runWorkersByCoord = new Map<string, Set<string>>()
  const liveRunParentBySession = new Map<string, LiveSession>()
  for (const [workerSid, runIds] of workerRunIdsBySession.entries()) {
    for (const runId of runIds) {
      const runHandle = runId.startsWith('run:') ? runId : `run:${runId}`
      const coord = resolveHandle(runHandle)
      if (!coord) continue
      const coordId = bareSessionId(coord.id)
      if (coordId === workerSid) continue
      let set = runWorkersByCoord.get(coordId)
      if (!set) {
        set = new Set<string>()
        runWorkersByCoord.set(coordId, set)
      }
      set.add(workerSid)
      if (!liveRunParentBySession.has(workerSid)) {
        liveRunParentBySession.set(workerSid, coord)
      }
    }
  }

  // Compute direct in-session running children per session id.
  const directChildrenById = new Map<string, number>()
  for (const s of sessions) {
    const sid = bareSessionId(s.id)
    const ps = (s.paneKey ? psByPane.get(s.paneKey) : undefined) ?? psBySessionId.get(sid)
    const count = (ps?.children ?? []).filter(isChildActive).length
    if (count > 0) directChildrenById.set(sid, count)
  }

  // Process inbox messages chronologically (oldest -> newest) so delegation direction is established before replies/asks.
  const sortedInbox = [...inboxMessages].sort((a, b) => parseIsoMs(a.created_at) - parseIsoMs(b.created_at))
  const delegatedTargetsByCoord = new Map<string, Set<string>>()
  const lastOutReplyById = new Map<string, { ts: number; to: LiveSession }>()
  const lastInDelegById = new Map<string, { ts: number; from: LiveSession }>()
  const repliedThreadIds = new Set<string>()
  for (const m of sortedInbox) {
    if (m.thread_id && AGENT_REPLY_TYPES.has((m.type || '').toLowerCase())) {
      repliedThreadIds.add(m.thread_id)
    }
  }

  const isKnownSubordinate = (workerId: string, coordId: string): boolean => {
    if (isParentPaneDescendant(workerId, coordId)) return true
    if (runWorkersByCoord.get(coordId)?.has(workerId)) return true
    if (delegatedTargetsByCoord.get(coordId)?.has(workerId)) return true
    // Non-Bot asking a Bot is normally subordinate -> Bot unless the Bot explicitly delegated the reverse way.
    if (resolvedBotById.has(coordId) && !resolvedBotById.has(workerId)) return true
    return false
  }

  const unreadDelegationsBySender = new Map<string, number>()

  for (const m of sortedInbox) {
    const msgType = (m.type || '').toLowerCase()
    const ts = parseIsoMs(m.created_at)
    if (ts <= 0) continue
    const fromSess = resolveHandle(m.from_handle) ?? sessionFromPaneKey(m.sender_pane_key)
    const toSess = resolveHandle(m.to_handle)
    if (!fromSess || !toSess || bareSessionId(fromSess.id) === bareSessionId(toSess.id)) continue

    const fid = bareSessionId(fromSess.id)
    const tid = bareSessionId(toSess.id)

    if (DELEGATION_REQUEST_TYPES.has(msgType)) {
      // Subordinate asking its coordinator/Bot for clarification must NOT invert hierarchy!
      if (msgType === 'question' && isKnownSubordinate(fid, tid)) {
        continue
      }
      let set = delegatedTargetsByCoord.get(fid)
      if (!set) {
        set = new Set<string>()
        delegatedTargetsByCoord.set(fid, set)
      }
      set.add(tid)
      const prev = lastInDelegById.get(tid)
      if (!prev || ts >= prev.ts) {
        lastInDelegById.set(tid, { ts, from: fromSess })
      }
      // Unread recent delegation (target has not even woken up yet) counts as pending active child on sender.
      const isUnread = m.read === 0 || m.read === false
      const isReplied = Boolean(m.id && repliedThreadIds.has(m.id))
      if (isUnread && !isReplied && nowMs - ts <= UNREAD_DELEGATION_WINDOW_MS) {
        unreadDelegationsBySender.set(fid, (unreadDelegationsBySender.get(fid) ?? 0) + 1)
      }
    } else if (AGENT_REPLY_TYPES.has(msgType)) {
      if (msgType === 'worker_done') {
        // `worker_done` is ALWAYS child -> coordinator (even when addressed to a sub-coordinator's `dispatch:` handle).
        let set = delegatedTargetsByCoord.get(tid)
        if (!set) {
          set = new Set<string>()
          delegatedTargetsByCoord.set(tid, set)
        }
        set.add(fid)
        const prev = lastOutReplyById.get(fid)
        if (!prev || ts >= prev.ts) {
          lastOutReplyById.set(fid, { ts, to: toSess })
        }
        continue
      }
      // Coordinator answering or steering its own subordinate is NOT an upward status report!
      if (isKnownSubordinate(tid, fid)) {
        continue
      }
      const toIsDispatch = (m.to_handle || '').trim().toLowerCase().startsWith('dispatch:')
      if (toIsDispatch && (msgType === 'answer' || (supervisedWorkerIds.has(tid) && !supervisedWorkerIds.has(fid)))) {
        continue
      }
      const prev = lastOutReplyById.get(fid)
      if (!prev || ts >= prev.ts) {
        lastOutReplyById.set(fid, { ts, to: toSess })
      }
    }
  }

  const resolvePromptSender = (parsed: ParsedInterAgentPrompt | null): LiveSession | undefined => {
    if (!parsed) return undefined
    if (parsed.fromSessionId) {
      const byId = sessionById.get(parsed.fromSessionId)
      if (byId) return byId
    }
    if (parsed.fromBotName) {
      const byBot = resolveBotHome(parsed.fromBotName)
      if (byBot) return byBot
    }
    if (parsed.fromStructWorkerHandle) {
      const bySw = resolveHandle(parsed.fromStructWorkerHandle)
      if (bySw) return bySw
    }
    if (parsed.fromDispatchHandle) {
      const byDisp = resolveHandle(parsed.fromDispatchHandle)
      if (byDisp) return byDisp
    }
    if (parsed.fromRunId) {
      const byRun = resolveHandle(`run:${parsed.fromRunId}`)
      if (byRun) return byRun
    }
    return undefined
  }

  // Resolve explicit agent-launched delegation targets (both from `worktree ps` prompt prefix and full transcript probe).
  const launchTargetById = new Map<string, LiveSession>()
  for (const s of sessions) {
    const sid = bareSessionId(s.id)
    if (resolvedBotById.has(sid)) continue
    const ps = (s.paneKey ? psByPane.get(s.paneKey) : undefined) ?? psBySessionId.get(sid)
    const prompt = (ps?.prompt ?? s.prompt ?? '').trim()
    const detected = launchDelegationsBySessionId.get(sid) ?? (prompt ? parseDelegatedLaunchPrompt(prompt) : null)
    if (!detected) continue
    let target: LiveSession | undefined
    if (detected.targetHandle) {
      target = resolveHandle(detected.targetHandle)
    } else if (detected.replyMessageId) {
      const orig = msgById.get(detected.replyMessageId)
      if (orig) {
        target = resolveHandle(orig.from_handle) ?? sessionFromPaneKey(orig.sender_pane_key)
      }
    }
    if (target && bareSessionId(target.id) !== sid) {
      launchTargetById.set(sid, target)
    }
  }

  // Build unified directed child -> parent edges for multi-hop active child propagation (`Bot -> Coord A -> Coord B -> Worker`).
  const parentIdsByChild = new Map<string, Set<string>>()
  const addParentEdge = (childId: string, parentId: string): void => {
    if (!childId || !parentId || childId === parentId) return
    let set = parentIdsByChild.get(childId)
    if (!set) {
      set = new Set<string>()
      parentIdsByChild.set(childId, set)
    }
    set.add(parentId)
  }

  // Add authoritative `worker-list` + `run-list` child -> coordinator edges.
  for (const [coordId, workerSet] of runWorkersByCoord.entries()) {
    for (const workerSid of workerSet) {
      addParentEdge(workerSid, coordId)
    }
  }

  for (const s of sessions) {
    const sid = bareSessionId(s.id)
    const ps = (s.paneKey ? psByPane.get(s.paneKey) : undefined) ?? psBySessionId.get(sid)
    const parentPane = ps?.parentPaneKey || null
    if (parentPane) {
      const parentSess = sessionFromPaneKey(parentPane)
      if (parentSess) addParentEdge(sid, bareSessionId(parentSess.id))
    }

    const parsed = parsedPromptById.get(sid)
    const stateStartedAt =
      typeof ps?.stateStartedAt === 'number' && Number.isFinite(ps.stateStartedAt)
        ? ps.stateStartedAt
        : s.stateStartedAt

    if (parsed && DELEGATION_REQUEST_TYPES.has(parsed.mailType)) {
      const requester = resolvePromptSender(parsed)
      if (requester) {
        const rid = bareSessionId(requester.id)
        // Only link if requester is NOT actually our subordinate asking a question.
        if (!(parsed.mailType === 'question' && isKnownSubordinate(rid, sid))) {
          addParentEdge(sid, rid)
        }
      }
    } else if (!resolvedBotById.has(sid)) {
      // Mid-chain coordinator receiving a downstream `worker_done`/status callback (or supervised worker)
      // while still operating under an unreplied upstream delegation.
      const inDeleg = lastInDelegById.get(sid)
      const outReply = lastOutReplyById.get(sid)
      const hasUnrepliedUpstream = Boolean(inDeleg && (!outReply || inDeleg.ts > outReply.ts))
      if (
        hasUnrepliedUpstream &&
        inDeleg &&
        (Boolean(parsed) || supervisedWorkerIds.has(sid) || !stateStartedAt || stateStartedAt <= inDeleg.ts + 15_000)
      ) {
        addParentEdge(sid, bareSessionId(inDeleg.from.id))
      }
    }

    // Link an active `agent launch` delegated task back to its launcher unless the launcher has moved on to a newer human turn.
    const launchTarget = launchTargetById.get(sid)
    if (launchTarget) {
      const targetId = bareSessionId(launchTarget.id)
      const targetPs = (launchTarget.paneKey ? psByPane.get(launchTarget.paneKey) : undefined) ?? psBySessionId.get(targetId)
      const targetStartedAt =
        typeof targetPs?.stateStartedAt === 'number' && Number.isFinite(targetPs.stateStartedAt)
          ? targetPs.stateStartedAt
          : launchTarget.stateStartedAt
      const targetParsed = parsedPromptById.get(targetId)
      const targetMovedOnToNewHumanTurn = Boolean(
        !targetParsed && targetStartedAt && stateStartedAt && targetStartedAt > stateStartedAt + 10_000
      )
      if (!targetMovedOnToNewHumanTurn) {
        addParentEdge(sid, targetId)
      }
    }
  }

  // Propagate every active child/worker upward across arbitrary hops (counting distinct active descendants per ancestor).
  const activeDescendantsById = new Map<string, Set<string>>()
  for (const s of sessions) {
    const sid = bareSessionId(s.id)
    const ownDirect = directChildrenById.get(sid) ?? 0
    const isActiveSource =
      s.rawState === 'working' || s.rawState === 'blocked' || s.rawState === 'waiting' || ownDirect > 0
    if (!isActiveSource) continue

    const visited = new Set<string>([sid])
    const queue: string[] = [...(parentIdsByChild.get(sid) ?? [])]
    while (queue.length > 0) {
      const ancId = queue.shift()!
      if (visited.has(ancId)) continue
      visited.add(ancId)
      let desc = activeDescendantsById.get(ancId)
      if (!desc) {
        desc = new Set<string>()
        activeDescendantsById.set(ancId, desc)
      }
      desc.add(sid)
      for (const nextParent of parentIdsByChild.get(ancId) ?? []) {
        if (!visited.has(nextParent)) queue.push(nextParent)
      }
    }
  }

  return sessions.map((s) => {
    const sid = bareSessionId(s.id)
    const ps = (s.paneKey ? psByPane.get(s.paneKey) : undefined) ?? psBySessionId.get(sid)
    const paneKey = s.paneKey || ps?.paneKey || ''
    const directChildren = directChildrenById.get(sid) ?? 0
    const delegatedDescendants = activeDescendantsById.get(sid)?.size ?? 0
    const unreadPending = unreadDelegationsBySender.get(sid) ?? 0
    const parentPane = ps?.parentPaneKey || null
    const parentSess = parentPane ? sessionFromPaneKey(parentPane) : undefined
    const runParentSess = liveRunParentBySession.get(sid)
    const hasLiveParent = Boolean(
      (parentPane && (livePaneKeys.has(parentPane) || psByPane.has(parentPane) || parentSess)) || runParentSess
    )
    const isSupervisedWorker = supervisedWorkerIds.has(sid)
    const botName = resolvedBotById.get(sid)
    const activityTitle = (ps?.activity?.title || '').trim() || undefined
    const prompt = (ps?.prompt ?? s.prompt ?? '').trim() || undefined
    const stateStartedAt =
      typeof ps?.stateStartedAt === 'number' && Number.isFinite(ps.stateStartedAt)
        ? ps.stateStartedAt
        : s.stateStartedAt
    const parsed = parsedPromptById.get(sid) ?? null

    const outReply = lastOutReplyById.get(sid)
    const inDeleg = lastInDelegById.get(sid)
    const launchTarget = launchTargetById.get(sid)

    const promptRequester = parsed && DELEGATION_REQUEST_TYPES.has(parsed.mailType) ? resolvePromptSender(parsed) : undefined
    const validPromptRequester =
      promptRequester && !(parsed?.mailType === 'question' && isKnownSubordinate(bareSessionId(promptRequester.id), sid))
        ? promptRequester
        : undefined
    const delegatedReviewerName =
      labelForSession(validPromptRequester) ??
      labelForSession(launchTarget) ??
      (hasLiveParent ? labelForSession(parentSess ?? runParentSess) : undefined) ??
      (!botName && (parsed || isSupervisedWorker || Boolean(outReply)) && (inDeleg || outReply)
        ? labelForSession(inDeleg?.from ?? outReply?.to)
        : undefined)

    const outReplyToIsBot = outReply ? resolvedBotById.has(bareSessionId(outReply.to.id)) : false
    const workerPreamble = prompt ? isOrcaWorkerPreamble(prompt) : false

    return {
      ...s,
      paneKey,
      activeChildCount: directChildren + delegatedDescendants + unreadPending,
      hasLiveParent,
      ...(isSupervisedWorker ? { isSupervisedWorker: true } : {}),
      ...(launchTarget
        ? { isAgentLaunchedDelegation: true, delegatedLaunchTargetSessionId: launchTarget.id }
        : {}),
      ...(botName ? { botName } : {}),
      ...(activityTitle ? { activityTitle } : {}),
      ...(prompt ? { prompt } : {}),
      ...(stateStartedAt ? { stateStartedAt } : {}),
      ...(parsed?.mailType ? { promptMailType: parsed.mailType } : {}),
      ...(parsed?.fromSessionId ? { promptMailFromSessionId: parsed.fromSessionId } : {}),
      ...(parsed?.fromRunId ? { promptMailFromRunId: parsed.fromRunId } : {}),
      ...(workerPreamble ? { isDispatchedWorkerPrompt: true } : {}),
      ...(outReply ? { lastOutgoingAgentReplyAt: outReply.ts, lastOutgoingAgentReplyToIsBot: outReplyToIsBot } : {}),
      ...(inDeleg ? { lastIncomingDelegationAt: inDeleg.ts } : {}),
      ...(delegatedReviewerName ? { delegatedReviewerName } : {})
    }
  })
}

const LAUNCH_PROBE_RECENT_WINDOW_MS = 15 * 60 * 1000
const MAX_LAUNCH_PROBES_PER_POLL = 4

export function createOrcaCliAdapter(): OrcaCliAdapter {
  const launchPromptCache = new Map<string, { promptKey: string; parsed: ParsedDelegatedLaunchPrompt | null }>()

  async function tryClickNativeChat(
    title: string,
    options?: FocusNativeChatOptions
  ): Promise<{ ok: boolean; via?: 'tab' | 'sidebar'; error?: string }> {
    const clean = title.trim()
    if (!clean) return { ok: false, error: '对话标题为空' }

    const rawQueries =
      clean.length > 14
        ? [clean.slice(0, 24), clean.slice(0, 12), clean.slice(0, 8)]
        : clean.length > 10
          ? [clean, clean.slice(0, 8)]
          : [clean, clean]
    const queries = rawQueries.filter((q, idx) => q.length > 0 && (idx === 0 || q !== rawQueries[idx - 1]))
    if (queries.length < 2) queries.push(clean)

    const initialDelay = Math.max(0, options?.initialDelayMs ?? 0)
    if (initialDelay > 0) await sleep(initialDelay)

    let lastClickError: string | undefined
    for (let attempt = 0; attempt < queries.length; attempt += 1) {
      if (attempt > 0) await sleep(attempt === 1 ? 240 : 320)
      const query = queries[attempt]
      const snap = await runOrcaJson(
        [
          'computer',
          'get-app-state',
          '--app',
          ORCA_BUNDLE_ID,
          `--query=${query}`,
          '--no-screenshot',
          '--json'
        ],
        8000,
        tmpdir()
      )
      if (!snap.ok) {
        return { ok: false, error: snap.error || '无法读取 Orca 窗口元素' }
      }
      const treeText = (snap.result as { snapshot?: { treeText?: string } } | null)?.snapshot?.treeText || ''
      const hits = findChatElementsInTree(treeText, clean)
      if (hits.length === 0) continue

      let retryOnNextAttempt = false
      for (const hit of hits) {
        const clickArgs = [
          'computer',
          'click',
          '--app',
          ORCA_BUNDLE_ID,
          '--element-index',
          String(hit.index),
          '--no-screenshot',
          '--json'
        ]
        let clicked = await runOrcaJson(clickArgs, 8000, tmpdir())
        if (!clicked.ok && shouldRetryClickWithRestoreWindow(clicked.error)) {
          // Explicit user click on 「去查看」 inside Orca: retry once with `--restore-window` when long title ends in `…`.
          clicked = await runOrcaJson([...clickArgs, '--restore-window'], 8000, tmpdir())
        }
        if (clicked.ok) {
          return { ok: true, via: hit.via }
        }
        lastClickError = clicked.error || '点击目标对话标签失败'
        if (shouldFallbackToNextClickCandidate(clicked.error)) {
          // Offscreen/unpainted virtualized element (`no clickable frame`): try remaining candidates or next retry snapshot.
          retryOnNextAttempt = true
          continue
        }
        return { ok: false, error: lastClickError }
      }
      if (!retryOnNextAttempt) break
    }
    return { ok: false, error: lastClickError || '未在当前窗口找到对应对话标签' }
  }

  async function probeLaunchDelegation(
    sessionId: string,
    psPrompt: string
  ): Promise<{ ok: boolean; parsed: ParsedDelegatedLaunchPrompt | null }> {
    const res = await runOrcaJson(
      ['agent', 'read', '--json', '--id', formatSessionRef(sessionId), '--limit', '100'],
      5000,
      tmpdir()
    )
    if (!res.ok) return { ok: false, parsed: null }
    const entries = ((res.result as { entries?: { kind?: string; role?: string; text?: string }[] } | null)?.entries ?? [])
    const targetPrefix = normalizeWhitespace(psPrompt).slice(0, 40)
    for (let i = entries.length - 1; i >= 0; i -= 1) {
      const entry = entries[i]
      if (entry.kind !== 'message' || entry.role !== 'user' || !entry.text?.trim()) continue
      if (targetPrefix && !normalizeWhitespace(entry.text).startsWith(targetPrefix)) {
        continue
      }
      return { ok: true, parsed: parseDelegatedLaunchPrompt(entry.text) }
    }
    return { ok: true, parsed: null }
  }

  return {
    async listWorktrees(): Promise<RawPsWorktree[]> {
      const psRes = await runOrcaJson(['worktree', 'ps', '--limit', '200', '--json'])
      if (!psRes.ok) throw new Error(psRes.error || '读取后台子任务状态失败')
      return ((psRes.result as { worktrees?: RawPsWorktree[] } | null)?.worktrees ?? []) as RawPsWorktree[]
    },

    async loadSessions(): Promise<{ sessions: LiveSession[]; worktrees: RawPsWorktree[] }> {
      const [listRes, psRes, inboxResInitial, workersRes, runsRes] = await Promise.all([
        runOrcaJson(['agent', 'list', '--json']),
        runOrcaJson(['worktree', 'ps', '--limit', '200', '--json']),
        runOrcaJson(['orchestration', 'inbox', '--limit', '100', '--full', '--json']),
        runOrcaJson(['orchestration', 'worker-list', '--limit', '100', '--full', '--json']),
        runOrcaJson(['orchestration', 'run-list', '--full', '--json'])
      ])
      if (!listRes.ok) throw new Error(listRes.error || '读取对话列表失败')
      if (!psRes.ok) throw new Error(psRes.error || '读取后台子任务状态失败')

      // If `--limit 100 --full` fails transiently (e.g. oversized bodies), fall back gracefully to smaller pages.
      let inboxRes = inboxResInitial
      if (!inboxRes.ok && !(inboxRes.error || '').includes('Unknown command')) {
        inboxRes = await runOrcaJson(['orchestration', 'inbox', '--limit', '50', '--full', '--json'])
      }
      if (!inboxRes.ok && !(inboxRes.error || '').includes('Unknown command')) {
        inboxRes = await runOrcaJson(['orchestration', 'inbox', '--limit', '20', '--full', '--json'])
      }

      const rows = ((listRes.result as { agents?: RawAgentRow[] } | null)?.agents ?? []) as RawAgentRow[]
      const sessions: LiveSession[] = []
      const liveIds = new Set<string>()
      for (const row of rows) {
        if (!row.orcaSessionId) continue
        const updatedAt = typeof row.updatedAt === 'number' && Number.isFinite(row.updatedAt) ? row.updatedAt : 0
        liveIds.add(bareSessionId(row.orcaSessionId))
        sessions.push({
          id: row.orcaSessionId,
          kind: row.kind === 'terminal' ? 'terminal' : 'chat',
          agent: row.agent || 'agent',
          rawState: normalizeState(row.state),
          worktreeId: row.worktreeId || '',
          workspace: row.workspace || '未分组工作区',
          repo: row.repo || '',
          paneKey: row.paneKey || '',
          title: (row.title || '').trim() || row.workspace || '未命名对话',
          lastAssistantMessage: (row.lastAssistantMessage || '').trim(),
          updatedAt,
          activeChildCount: 0,
          hasLiveParent: false
        })
      }

      // Prune stale cache entries for closed sessions.
      for (const cachedId of launchPromptCache.keys()) {
        if (!liveIds.has(cachedId)) launchPromptCache.delete(cachedId)
      }

      const worktrees = ((psRes.result as { worktrees?: RawPsWorktree[] } | null)?.worktrees ?? []) as RawPsWorktree[]
      const inboxMessages = (
        inboxRes.ok ? ((inboxRes.result as { messages?: RawInboxMessage[] } | null)?.messages ?? []) : []
      ) as RawInboxMessage[]
      const workers = (
        workersRes.ok ? ((workersRes.result as { workers?: RawWorkerRow[] } | null)?.workers ?? []) : []
      ) as RawWorkerRow[]
      const runs = (runsRes.ok ? ((runsRes.result as { runs?: RawRunRow[] } | null)?.runs ?? []) : []) as RawRunRow[]

      // First pass enrichment to identify which active/recent non-Bot chats need a one-time full launch prompt probe.
      const nowMs = Date.now()
      const initialEnriched = applyWorktreeHierarchy(sessions, worktrees, inboxMessages, nowMs, workers, runs)
      const launchDelegations = new Map<string, ParsedDelegatedLaunchPrompt>()
      const probeQueue: { sid: string; sessionId: string; prompt: string; promptKey: string }[] = []

      for (const s of initialEnriched) {
        const sid = bareSessionId(s.id)
        if (s.kind !== 'chat' || s.botName || s.promptMailType || s.isDispatchedWorkerPrompt || s.isSupervisedWorker) {
          continue
        }
        const prompt = (s.prompt || '').trim()
        if (!prompt || s.isAgentLaunchedDelegation) continue
        const promptKey = normalizeWhitespace(prompt)
        const cached = launchPromptCache.get(sid)
        if (cached && cached.promptKey === promptKey) {
          if (cached.parsed) launchDelegations.set(sid, cached.parsed)
          continue
        }
        const isActiveOrRecent =
          s.rawState === 'working' || (s.updatedAt > 0 && nowMs - s.updatedAt <= LAUNCH_PROBE_RECENT_WINDOW_MS)
        if (isActiveOrRecent && probeQueue.length < MAX_LAUNCH_PROBES_PER_POLL) {
          probeQueue.push({ sid, sessionId: s.id, prompt, promptKey })
        }
      }

      if (probeQueue.length > 0) {
        const probed = await Promise.all(
          probeQueue.map(async (item) => ({
            ...item,
            outcome: await probeLaunchDelegation(item.sessionId, item.prompt)
          }))
        )
        for (const res of probed) {
          if (res.outcome.ok) {
            launchPromptCache.set(res.sid, { promptKey: res.promptKey, parsed: res.outcome.parsed })
          }
          if (res.outcome.parsed) launchDelegations.set(res.sid, res.outcome.parsed)
        }
      }

      if (launchDelegations.size === 0) {
        return { sessions: initialEnriched, worktrees }
      }
      return {
        sessions: applyWorktreeHierarchy(sessions, worktrees, inboxMessages, nowMs, workers, runs, launchDelegations),
        worktrees
      }
    },

    async focusBotChat(botName: string, sessionId: string): Promise<{ ok: boolean; error?: string }> {
      const bot = botName.trim()
      const bareId = sessionId.replace(/^chat:/, '').replace(/^orca_session_id:/, '').trim()
      if (!bot || !bareId) return { ok: false, error: '缺少 bot 名称或会话编号' }
      const res = await runOrcaJson(
        ['bot', 'chats', 'open', `--chat=${bareId}`, `--bot=${bot}`, '--focus', '--json'],
        10000,
        tmpdir()
      )
      if (!res.ok) {
        return { ok: false, error: res.error || '打开 bot 对话失败' }
      }
      const focused = (res.result as { focused?: boolean } | null)?.focused
      if (focused === false) {
        return { ok: false, error: 'bot 对话已打开但未获得焦点' }
      }
      return { ok: true }
    },

    async focusNativeChatTab(
      title: string,
      options?: FocusNativeChatOptions
    ): Promise<{ ok: boolean; via?: 'tab' | 'sidebar'; error?: string }> {
      return tryClickNativeChat(title, options)
    },

    async focusSession(session: LiveSession): Promise<{ ok: boolean; message?: string }> {
      if (session.botName) {
        const res = await this.focusBotChat(session.botName, session.id)
        if (res.ok) return { ok: true }
      }
      if (session.kind === 'terminal' && session.paneKey) {
        const list = await runOrcaJson(['terminal', 'list', '--json'])
        if (list.ok) {
          const terms = ((list.result as { terminals?: RawTerminalRow[] } | null)?.terminals ?? []) as RawTerminalRow[]
          const hit = terms.find((t) => t.tabId && t.leafId && `${t.tabId}:${t.leafId}` === session.paneKey && t.handle)
          if (hit?.handle) {
            const sw = await runOrcaJson(['terminal', 'switch', '--terminal', hit.handle, '--json'])
            if (sw.ok) return { ok: true }
          }
        }
      }
      if (session.kind === 'chat') {
        const jumped = await tryClickNativeChat(session.title)
        if (jumped.ok) return { ok: true }
      }
      if (!session.worktreeId) {
        return { ok: false, message: `请在左侧栏点击工作区「${session.workspace}」中的「${session.title}」` }
      }
      const wtSelector = /^(?:folder:|id:|identity:|name:|path:)/.test(session.worktreeId)
        ? session.worktreeId
        : `id:${session.worktreeId}`
      const act = await runOrcaJson(['worktree', 'activate', '--worktree', wtSelector, '--json'])
      if (!act.ok) {
        return {
          ok: false,
          message: `未能自动切到该标签，请在左侧栏打开「${session.workspace}」中的「${session.title}」`
        }
      }
      if (session.kind === 'chat') {
        const jumped = await tryClickNativeChat(session.title, { initialDelayMs: 180 })
        if (jumped.ok) return { ok: true }
      }
      return { ok: true, message: `已打开工作区「${session.workspace}」，点击「${session.title}」即可` }
    },

    async sendReply(session: LiveSession, text: string): Promise<{ ok: boolean; message?: string }> {
      const body = text.trim()
      if (!body) return { ok: false, message: '请输入回复内容' }
      if (session.kind !== 'chat') {
        return { ok: false, message: '终端类智能体请点击「去查看」后在终端中回复' }
      }
      const res = await runOrcaJson(
        ['agent', 'send', '--json', '--id', formatSessionRef(session.id), `--text=${body}`],
        20000
      )
      if (!res.ok) {
        return { ok: false, message: res.error || '发送回复失败' }
      }
      return { ok: true, message: '已发送回复，状态已切回进行中' }
    },

    async readLatestReply(sessionId: string): Promise<{ ok: boolean; text: string; error?: string }> {
      const res = await runOrcaJson(['agent', 'read', '--json', '--id', formatSessionRef(sessionId), '--limit', '100'])
      if (!res.ok) {
        return { ok: false, text: '', error: res.error || '读取对话记录失败' }
      }
      const entries = ((res.result as { entries?: { kind?: string; role?: string; text?: string }[] } | null)?.entries ?? [])
      for (let i = entries.length - 1; i >= 0; i -= 1) {
        const entry = entries[i]
        if (entry.kind === 'message' && entry.role === 'assistant' && entry.text?.trim()) {
          const full = entry.text.trim()
          // Stay safely below Orca's 16 KiB per-text render cap (UTF-8 Chinese chars are 3 bytes).
          const maxChars = 4000
          if (full.length > maxChars) {
            return {
              ok: true,
              text: `${full.slice(0, maxChars).trimEnd()}\n\n...（完整回复较长，请点击「去查看」回到原对话阅读全文）`
            }
          }
          return { ok: true, text: full }
        }
      }
      return { ok: true, text: '暂未读到助手正文回复。' }
    }
  }
}
