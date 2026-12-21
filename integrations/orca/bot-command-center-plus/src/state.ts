// Pure state machine for the three-state review board:
// working (进行中, including coordinators still waiting on live child workers/subagents)
// -> review (待我审查, persistent intermediate state only after ALL background work finishes)
// -> done (已完成, explicit manual sign-off).
import type { LiveSession, RawAgentState, ReviewBucket, ReviewCard, WorkspaceOption } from './protocol'

export interface StoredSessionRecord {
  id: string
  bucket: ReviewBucket
  lastRawState: RawAgentState
  lastUpdatedAt: number
  lastReplyHash: string
  reviewSinceAt: number | null
  completedAt: number | null
  readAt?: number | null
  completedTurnAt: number | null
  completedReplyHash: string | null
  pendingReplyAt?: number | null
  pendingBaseUpdatedAt?: number | null
  pendingBaseReplyHash?: string | null
  /** Tracks a coordinator that emitted an interim progress update while child workers were still running. */
  waitingForChildren?: boolean
  waitingChildrenBaseUpdatedAt?: number | null
  waitingChildrenBaseReplyHash?: string | null
  childrenClearedAt?: number | null
  /** Tracks latest observed prompt hash, direct human turn start time, and whether an unanswered human turn is open. */
  lastPromptHash?: string | null
  lastHumanPromptAt?: number | null
  pendingHumanTurn?: boolean
  /** Prompt hash recognized as an agent-launched delegation (survives restarts/transcript scrolling until prompt changes). */
  agentDelegatedPromptHash?: string | null
  manualReopenAt?: number | null
  lastSeenAt: number
}

export interface PersistedReviewStore {
  version: 1
  bootstrapped: boolean
  /** One-time migration flag to clear legacy pre-v2 misclassified `pendingHumanTurn` on active delegated handoffs. */
  delegationMigrationV3?: boolean
  records: Record<string, StoredSessionRecord>
}

const PRUNE_AFTER_MS = 7 * 24 * 60 * 60 * 1000
const QUICK_REPLY_GRACE_MS = 20_000
const CHILD_HANDOFF_GRACE_MS = 45_000
const COLD_AGENT_REPLY_WINDOW_MS = 3 * 60 * 1000
const STALE_DISCOVERY_MS = 10 * 60 * 1000
const TIMESTAMP_JITTER_MS = 5_000

export function emptyStore(): PersistedReviewStore {
  return { version: 1, bootstrapped: false, delegationMigrationV3: true, records: {} }
}

export function normalizeStore(raw: unknown): PersistedReviewStore {
  if (!raw || typeof raw !== 'object') return emptyStore()
  const v = raw as Partial<PersistedReviewStore>
  if (v.version !== 1 || !v.records || typeof v.records !== 'object') return emptyStore()
  return {
    version: 1,
    bootstrapped: Boolean(v.bootstrapped),
    ...(v.delegationMigrationV3 ? { delegationMigrationV3: true } : {}),
    records: { ...v.records }
  }
}

/** Deterministic lightweight hash to detect a new assistant reply even if timestamps match or are absent. */
export function hashText(text: string): string {
  const input = (text || '').trim()
  let h = 2166136261
  for (let i = 0; i < input.length; i += 1) {
    h ^= input.charCodeAt(i)
    h = Math.imul(h, 16777619)
  }
  return `${input.length}:${(h >>> 0).toString(36)}`
}

export function compactReply(text: string, maxLen = 140): string {
  const cleaned = (text || '')
    .replace(/```[\s\S]*?```/g, ' [代码段] ')
    .replace(/```[\s\S]*$/g, ' [代码段] ')
    // Linear-time markdown link stripping (angle-bracket paths, nested parens, and truncated unclosed links).
    .replace(/\[([^\]]+)\]\(<[^>\n]+>\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^()\n]*(?:\([^()\n]*\)[^()\n]*)*\)/g, '$1')
    .replace(/\[([^\]]+)\]\([^)\n]*$/g, '$1')
    // Strip any stray raw file:// URIs or angle-bracket file paths.
    .replace(/file:\/\/\/\S+/gi, '')
    .replace(/<[^>]*\/[^>]*>/g, '')
    .replace(/[#>*_`]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
  if (!cleaned) return ''
  return cleaned.length > maxLen ? `${cleaned.slice(0, maxLen).trimEnd()}...` : cleaned
}

export function parseHiddenWorkspaces(raw: unknown): string[] {
  if (typeof raw !== 'string') return []
  return raw
    .split(/[,，\n]+/)
    .map((s) => s.trim())
    .filter(Boolean)
}

export function isWorkspaceHidden(workspaceName: string, hiddenWorkspaces: readonly string[]): boolean {
  const target = workspaceName.trim().toLowerCase()
  if (!target) return false
  return hiddenWorkspaces.some((w) => w.trim().toLowerCase() === target)
}

function hasReplyTextChanged(
  session: LiveSession,
  replyHash: string,
  baseReplyHash: string | null | undefined
): boolean {
  return (
    baseReplyHash !== null &&
    baseReplyHash !== undefined &&
    replyHash !== baseReplyHash &&
    session.lastAssistantMessage.trim() !== ''
  )
}

function hasNewerReply(
  session: LiveSession,
  replyHash: string,
  baseUpdatedAt: number | null | undefined,
  baseReplyHash: string | null | undefined,
  promptChanged = false
): boolean {
  if (session.lastAssistantMessage.trim() === '') return false
  if (hasReplyTextChanged(session, replyHash, baseReplyHash)) return true
  // Guard against 1-ms timestamp jitter when Orca reopens a sleeping historical session with identical reply text:
  // only resurrect on timestamp alone if time advanced meaningfully (>5s) AND the prompt changed (or no base hash exists).
  const timeAdvancedSignificantly =
    baseUpdatedAt !== null &&
    baseUpdatedAt !== undefined &&
    baseUpdatedAt > 0 &&
    session.updatedAt > 0 &&
    session.updatedAt - baseUpdatedAt > TIMESTAMP_JITTER_MS
  if (!timeAdvancedSignificantly) return false
  return promptChanged || !baseReplyHash
}

export interface ReconcileOptions {
  now: number
  seedExistingDoneOnFirstRun: boolean
}

export interface ReconcileResult {
  store: PersistedReviewStore
  newlyInReview: LiveSession[]
}

function clearPendingFields(): Pick<
  StoredSessionRecord,
  | 'pendingReplyAt'
  | 'pendingBaseUpdatedAt'
  | 'pendingBaseReplyHash'
  | 'waitingForChildren'
  | 'waitingChildrenBaseUpdatedAt'
  | 'waitingChildrenBaseReplyHash'
  | 'childrenClearedAt'
> {
  return {
    pendingReplyAt: null,
    pendingBaseUpdatedAt: null,
    pendingBaseReplyHash: null,
    waitingForChildren: false,
    waitingChildrenBaseUpdatedAt: null,
    waitingChildrenBaseReplyHash: null,
    childrenClearedAt: null
  }
}

function computeHumanTurnTracking(
  s: LiveSession,
  old: StoredSessionRecord | undefined,
  now: number,
  runLegacyDelegationMigration = false
): {
  promptHash: string | null
  humanPromptAt: number | null
  pendingHumanTurn: boolean
  agentDelegatedPromptHash: string | null
  manualReopenAt: number | null
  promptChanged: boolean
} {
  const promptText = (s.prompt || '').trim()
  const promptHash = promptText ? hashText(promptText) : (old?.lastPromptHash ?? null)
  const promptChanged = Boolean(old?.lastPromptHash && promptHash && old.lastPromptHash !== promptHash)
  const isMailPrompt = Boolean(s.promptMailType)
  const isWorkerPrompt = Boolean(s.isDispatchedWorkerPrompt)
  const persistedDelegatedPrompt = Boolean(
    !promptChanged && old?.agentDelegatedPromptHash && promptHash && old.agentDelegatedPromptHash === promptHash
  )
  const isAgentDelegatedPrompt = Boolean(s.isAgentLaunchedDelegation) || persistedDelegatedPrompt
  let humanPromptAt = old?.lastHumanPromptAt ?? null
  // Only carry `pendingHumanTurn` when a real human prompt/reopen was recorded (`humanPromptAt !== null`),
  // so an agent-reviewed worker that previously slipped into `review` can be cleanly evicted on reload.
  let pendingHumanTurn = Boolean(old?.pendingHumanTurn && humanPromptAt !== null)
  const manualReopenAt = old?.manualReopenAt ?? null

  if (isAgentDelegatedPrompt && !promptChanged && !manualReopenAt) {
    // Clean up legacy misclassified `pendingHumanTurn` on an agent-launched delegation session (same prompt hash).
    pendingHumanTurn = false
    humanPromptAt = null
  }

  // One-time upgrade migration: clear pre-v2 stale `pendingHumanTurn` on a non-Bot session that was launched via
  // `agent launch` before launch-prompt detection existed and is now actively running a Bot/coordinator `handoff`
  // (having already reported back to its upstream Bot/coordinator with no manual reopen).
  if (
    runLegacyDelegationMigration &&
    pendingHumanTurn &&
    !manualReopenAt &&
    !s.botName &&
    (s.rawState === 'working' || (s.activeChildCount ?? 0) > 0) &&
    (s.promptMailType || '').toLowerCase() === 'handoff' &&
    (s.lastOutgoingAgentReplyAt ?? 0) >= (humanPromptAt ?? 0)
  ) {
    pendingHumanTurn = false
    humanPromptAt = null
  }

  if (promptText && !isMailPrompt && !isWorkerPrompt && !isAgentDelegatedPrompt) {
    const repeatFastTurn =
      Boolean(old) &&
      old!.lastRawState === 'done' &&
      s.rawState === 'done' &&
      s.updatedAt - (old?.lastUpdatedAt ?? 0) > TIMESTAMP_JITTER_MS &&
      s.lastAssistantMessage.trim() !== ''
    if (s.rawState === 'working') {
      const started = s.stateStartedAt && s.stateStartedAt > 0 ? s.stateStartedAt : now
      if (humanPromptAt === null || started > humanPromptAt || promptChanged) {
        humanPromptAt = started
      }
      pendingHumanTurn = true
    } else if (promptChanged || repeatFastTurn) {
      const turnTs = s.updatedAt > 0 ? s.updatedAt : now
      if (humanPromptAt === null || turnTs > humanPromptAt) {
        humanPromptAt = turnTs
      }
      pendingHumanTurn = true
    }
  }
  return {
    promptHash,
    humanPromptAt,
    pendingHumanTurn,
    agentDelegatedPromptHash: isAgentDelegatedPrompt ? promptHash : null,
    manualReopenAt,
    promptChanged
  }
}

/**
 * Determines whether a finished (`done`) turn is owned by another live Bot/coordinator
 * (so the Bot/coordinator reviews it rather than pushing a duplicate card to the user's review queue).
 */
export function isAgentReviewedTurn(
  s: LiveSession,
  lastHumanPromptAt: number | null,
  pendingHumanTurn = false,
  manualReopenAt: number | null = null,
  persistedAgentDelegatedPrompt = false
): boolean {
  const outReplyAt = s.lastOutgoingAgentReplyAt ?? 0
  const inDelegAt = s.lastIncomingDelegationAt ?? 0
  const humanAt = lastHumanPromptAt ?? 0

  // 0a. Manual reopen always wins until a newer reply/update supersedes it.
  if (manualReopenAt && manualReopenAt >= Math.max(s.updatedAt, outReplyAt, inDelegAt)) {
    return false
  }

  // Did this session send an outgoing status/worker_done/answer/merge_ready report for THIS turn?
  // Strict `outReplyAt >= humanAt` (no backward slack) so a quick human follow-up right after a report is never swallowed.
  const sentReplyThisTurn =
    outReplyAt > 0 &&
    (humanAt > 0
      ? outReplyAt >= humanAt
      : s.updatedAt > 0
        ? s.updatedAt >= outReplyAt - 5_000 && s.updatedAt - outReplyAt <= COLD_AGENT_REPLY_WINDOW_MS
        : false)

  // 0b. Direct human turn vs agent-launched session reporting back to Bot/coordinator:
  // - If an upstream delegation interleaved AFTER the human started typing (`inDelegAt > humanAt`),
  //   NEVER swallow the user's unanswered direct question (even if the agent replied to the injected mail).
  // - Otherwise, if a non-Bot session that started with a plain non-mail prompt (e.g. `agent launch` by a coordinator Bot)
  //   explicitly sent an upward status/worker_done/answer/merge_ready report during THIS turn,
  //   route review to the upstream recipient instead of trapping it in the human review queue.
  const hasInterleavedDelegation = humanAt > 0 && inDelegAt > humanAt
  if (pendingHumanTurn && humanAt > 0) {
    if (!s.botName && sentReplyThisTurn && !hasInterleavedDelegation) {
      return true
    }
    return false
  }

  // 1. Direct orchestrated child worker, supervised worker registered in `worker-list`,
  //    agent-launched delegated turn, or permanent worker signatures surviving restarts/inbox eviction.
  if (
    s.hasLiveParent ||
    s.isSupervisedWorker ||
    s.isAgentLaunchedDelegation ||
    persistedAgentDelegatedPrompt ||
    s.promptMailFromRunId ||
    s.isDispatchedWorkerPrompt
  ) {
    return true
  }

  // 2. Bots (e.g. a home coordinator Bot) are top-level human review surfaces unless they explicitly replied to ANOTHER Bot.
  if (s.botName) {
    return Boolean(s.lastOutgoingAgentReplyToIsBot && sentReplyThisTurn)
  }

  if (sentReplyThisTurn) return true

  // 3. Current turn was triggered by an Orca inter-agent mail envelope (`──── From: ... (<type>) ────`).
  const mailType = (s.promptMailType || '').toLowerCase()
  if (mailType) {
    // 3a. Direct question/handoff/directive/dispatch from another agent/Bot -> requester reviews it.
    if (mailType === 'question' || mailType === 'handoff' || mailType === 'directive' || mailType === 'dispatch') {
      if (humanAt <= Math.max(inDelegAt, outReplyAt, s.updatedAt)) {
        return true
      }
    }
    // 3b. Status/answer/worker_done callback from a downstream peer:
    //     Only treat as agent-reviewed when this session itself is operating under a live upstream
    //     Bot/coordinator delegation with no newer direct human turn since that delegation.
    const latestUpstreamAt = Math.max(inDelegAt, outReplyAt)
    if (latestUpstreamAt > 0 && latestUpstreamAt >= humanAt) {
      return true
    }
  }

  return false
}

/**
 * Reconciles live Orca sessions with persisted review decisions.
 *
 * Core invariants:
 * 1. `working` OR having any active child worker/subagent/delegated peer (`activeChildCount > 0`) ALWAYS stays in `working`
 *    (even if the coordinator emitted an interim progress update and went idle waiting for children).
 * 2. When `activeChildCount` drops to 0 while the coordinator still shows the interim reply,
 *    hold in `working` for a short handoff grace window (`CHILD_HANDOFF_GRACE_MS`) so Orca can wake
 *    the coordinator to produce its final summary before entering `review`.
 * 3. `blocked` / `waiting` ALWAYS enters `review` (needs human decision immediately).
 * 4. Dispatched workers and agent/Bot-delegated turns report back to their Bot or upstream coordinator
 *    rather than cluttering the user's `review` queue; direct human turns on the same session still enter `review`.
 * 5. `done` human-owned sessions and top-level Bots stay in `review` until the user explicitly clicks「确认完成」.
 * 6. Viewing/focusing a session NEVER clears `review`.
 */
export function reconcileSessions(
  prevInput: PersistedReviewStore,
  sessions: readonly LiveSession[],
  options: ReconcileOptions
): ReconcileResult {
  const prev = normalizeStore(prevInput)
  const nextRecords: Record<string, StoredSessionRecord> = {}
  const liveIds = new Set<string>()
  const newlyInReview: LiveSession[] = []
  const isFirstRun = !prev.bootstrapped
  const runLegacyDelegationMigration = !prev.delegationMigrationV3 && sessions.length > 0

  for (const s of sessions) {
    liveIds.add(s.id)
    const old = prev.records[s.id]
    const replyHash = hashText(s.lastAssistantMessage)
    const activeChildren = s.activeChildCount ?? 0
    const { promptHash, humanPromptAt, pendingHumanTurn, agentDelegatedPromptHash, manualReopenAt, promptChanged } =
      computeHumanTurnTracking(s, old, options.now, runLegacyDelegationMigration)
    const promptMeta = {
      lastPromptHash: promptHash,
      lastHumanPromptAt: humanPromptAt,
      pendingHumanTurn,
      agentDelegatedPromptHash,
      manualReopenAt
    }
    let record: StoredSessionRecord

    // Rule A: Blocked / waiting needs human attention — unless the owner already marked it 已阅 and
    // nothing new arrived (a new reply/prompt resurfaces it below).
    const readSticks = old?.bucket === 'read' && replyHash === old.lastReplyHash && !promptChanged
    if ((s.rawState === 'blocked' || s.rawState === 'waiting') && !readSticks) {
      const enteredReview = !old || old.bucket !== 'review'
      record = {
        id: s.id,
        bucket: 'review',
        lastRawState: s.rawState,
        lastUpdatedAt: s.updatedAt,
        lastReplyHash: replyHash,
        reviewSinceAt: old?.bucket === 'review' ? (old.reviewSinceAt ?? options.now) : options.now,
        completedAt: null,
        completedTurnAt: null,
        completedReplyHash: null,
        ...clearPendingFields(),
        ...promptMeta,
        lastSeenAt: options.now
      }
      if (enteredReview && !isFirstRun) newlyInReview.push(s)
      nextRecords[s.id] = record
      continue
    }

    // Rule B: Actively running OR still waiting on live child workers/subagents/delegated peers -> ALWAYS `working`!
    if (s.rawState === 'working' || activeChildren > 0) {
      const waitingOnly = s.rawState !== 'working' && activeChildren > 0
      record = {
        id: s.id,
        bucket: 'working',
        lastRawState: s.rawState,
        lastUpdatedAt: s.updatedAt,
        lastReplyHash: replyHash,
        reviewSinceAt: null,
        completedAt: null,
        completedTurnAt: null,
        completedReplyHash: null,
        pendingReplyAt: null,
        pendingBaseUpdatedAt: null,
        pendingBaseReplyHash: null,
        waitingForChildren: waitingOnly,
        waitingChildrenBaseUpdatedAt: waitingOnly ? s.updatedAt : null,
        waitingChildrenBaseReplyHash: waitingOnly ? replyHash : null,
        childrenClearedAt: null,
        ...promptMeta,
        lastSeenAt: options.now
      }
      nextRecords[s.id] = record
      continue
    }

    // From here on: s.rawState === 'done' AND activeChildren === 0.

    // Rule C: Subordinate worker or Bot/upstream-delegated reply turn -> reviewed by its Bot/coordinator, not user queue.
    if (isAgentReviewedTurn(s, humanPromptAt, pendingHumanTurn, manualReopenAt, Boolean(agentDelegatedPromptHash))) {
      record = {
        id: s.id,
        bucket: 'done',
        lastRawState: 'done',
        lastUpdatedAt: s.updatedAt,
        lastReplyHash: replyHash,
        reviewSinceAt: null,
        completedAt: old?.completedAt ?? (s.updatedAt > 0 ? s.updatedAt : options.now),
        completedTurnAt: s.updatedAt,
        completedReplyHash: replyHash,
        ...clearPendingFields(),
        ...promptMeta,
        pendingHumanTurn: false,
        lastSeenAt: options.now
      }
      nextRecords[s.id] = record
      continue
    }

    if (!old) {
      // Seed quietly into `done` when:
      // - Initial bootstrap on first run (`isFirstRun && seedExistingDoneOnFirstRun`)
      // - Brand-new empty chat/terminal with no assistant reply yet
      // - A sleeping historical chat (>10 min old) that just reappeared in Orca's list when user opened an old workspace
      const isStaleHistoricalRediscovery =
        options.seedExistingDoneOnFirstRun && s.updatedAt > 0 && options.now - s.updatedAt > STALE_DISCOVERY_MS
      if ((isFirstRun && options.seedExistingDoneOnFirstRun) || s.lastAssistantMessage.trim() === '' || isStaleHistoricalRediscovery) {
        record = {
          id: s.id,
          bucket: 'done',
          lastRawState: 'done',
          lastUpdatedAt: s.updatedAt,
          lastReplyHash: replyHash,
          reviewSinceAt: null,
          completedAt: s.updatedAt > 0 ? s.updatedAt : options.now,
          completedTurnAt: s.updatedAt,
          completedReplyHash: replyHash,
          ...clearPendingFields(),
          ...promptMeta,
          pendingHumanTurn: false,
          lastSeenAt: options.now
        }
      } else {
        record = {
          id: s.id,
          bucket: 'review',
          lastRawState: 'done',
          lastUpdatedAt: s.updatedAt,
          lastReplyHash: replyHash,
          reviewSinceAt: s.updatedAt > 0 ? s.updatedAt : options.now,
          completedAt: null,
          completedTurnAt: null,
          completedReplyHash: null,
          ...clearPendingFields(),
          ...promptMeta,
          lastSeenAt: options.now
        }
        if (!isFirstRun) newlyInReview.push(s)
      }
    } else if (old.bucket === 'read') {
      // 已阅: stays read until the owner moves it back or a genuinely new reply arrives (then re-review).
      const replyChanged = replyHash !== old.lastReplyHash && s.lastAssistantMessage.trim() !== ''
      if (replyChanged) {
        record = {
          ...old,
          bucket: 'review',
          lastRawState: 'done',
          lastUpdatedAt: s.updatedAt,
          lastReplyHash: replyHash,
          reviewSinceAt: s.updatedAt > 0 ? s.updatedAt : options.now,
          readAt: null,
          completedAt: null,
          completedTurnAt: null,
          completedReplyHash: null,
          ...clearPendingFields(),
          ...promptMeta,
          lastSeenAt: options.now
        }
        newlyInReview.push(s)
      } else {
        record = {
          ...old,
          bucket: 'read',
          lastRawState: 'done',
          lastUpdatedAt: s.updatedAt,
          lastReplyHash: replyHash,
          ...clearPendingFields(),
          ...promptMeta,
          lastSeenAt: options.now
        }
      }
    } else if (old.bucket === 'done') {
      if (hasNewerReply(s, replyHash, old.completedTurnAt, old.completedReplyHash, promptChanged)) {
        record = {
          ...old,
          bucket: 'review',
          lastRawState: 'done',
          lastUpdatedAt: s.updatedAt,
          lastReplyHash: replyHash,
          reviewSinceAt: s.updatedAt > 0 ? s.updatedAt : options.now,
          completedAt: null,
          completedTurnAt: null,
          completedReplyHash: null,
          ...clearPendingFields(),
          ...promptMeta,
          lastSeenAt: options.now
        }
        newlyInReview.push(s)
      } else {
        record = {
          ...old,
          lastRawState: 'done',
          lastUpdatedAt: s.updatedAt,
          ...promptMeta,
          lastSeenAt: options.now
        }
      }
    } else if (old.bucket === 'working') {
      if (old.waitingForChildren) {
        // Coordinator's children just finished: wait briefly for Orca to wake coordinator for final synthesis.
        // Require actual assistant reply text change so metadata/mail-delivery `updatedAt` bumps cannot bust the grace window!
        const gotFinalReply = hasReplyTextChanged(s, replyHash, old.waitingChildrenBaseReplyHash)
        const clearedAt = old.childrenClearedAt ?? options.now
        if (gotFinalReply) {
          record = {
            ...old,
            bucket: 'review',
            lastRawState: 'done',
            lastUpdatedAt: s.updatedAt,
            lastReplyHash: replyHash,
            reviewSinceAt: options.now,
            completedAt: null,
            completedTurnAt: null,
            completedReplyHash: null,
            ...clearPendingFields(),
            ...promptMeta,
            lastSeenAt: options.now
          }
          newlyInReview.push(s)
        } else if (options.now - clearedAt < CHILD_HANDOFF_GRACE_MS) {
          record = {
            ...old,
            bucket: 'working',
            lastRawState: 'done',
            childrenClearedAt: clearedAt,
            ...promptMeta,
            lastSeenAt: options.now
          }
        } else {
          // Coordinator never woke after children exited: surface cleanly into review so nothing is lost.
          record = {
            ...old,
            bucket: 'review',
            lastRawState: 'done',
            lastUpdatedAt: s.updatedAt,
            lastReplyHash: replyHash,
            reviewSinceAt: options.now,
            completedAt: null,
            completedTurnAt: null,
            completedReplyHash: null,
            ...clearPendingFields(),
            ...promptMeta,
            lastSeenAt: options.now
          }
          newlyInReview.push(s)
        }
      } else if (old.pendingReplyAt != null) {
        // Quick-reply grace window: require actual new assistant reply text (not mere user-message `updatedAt` bump).
        const gotNewReply = hasReplyTextChanged(s, replyHash, old.pendingBaseReplyHash)
        if (gotNewReply) {
          record = {
            ...old,
            bucket: 'review',
            lastRawState: 'done',
            lastUpdatedAt: s.updatedAt,
            lastReplyHash: replyHash,
            reviewSinceAt: options.now,
            completedAt: null,
            completedTurnAt: null,
            completedReplyHash: null,
            ...clearPendingFields(),
            ...promptMeta,
            lastSeenAt: options.now
          }
          newlyInReview.push(s)
        } else if (options.now - old.pendingReplyAt < QUICK_REPLY_GRACE_MS) {
          record = {
            ...old,
            bucket: 'working',
            lastRawState: 'working',
            ...promptMeta,
            lastSeenAt: options.now
          }
        } else {
          record = {
            ...old,
            bucket: 'review',
            lastRawState: 'done',
            lastUpdatedAt: s.updatedAt,
            lastReplyHash: replyHash,
            reviewSinceAt: old.reviewSinceAt ?? (s.updatedAt > 0 ? s.updatedAt : options.now),
            ...clearPendingFields(),
            ...promptMeta,
            lastSeenAt: options.now
          }
        }
      } else {
        // Real transition from working -> done (with zero active children): enter persistent review state!
        record = {
          ...old,
          bucket: 'review',
          lastRawState: 'done',
          lastUpdatedAt: s.updatedAt,
          lastReplyHash: replyHash,
          reviewSinceAt: options.now,
          completedAt: null,
          completedTurnAt: null,
          completedReplyHash: null,
          ...clearPendingFields(),
          ...promptMeta,
          lastSeenAt: options.now
        }
        newlyInReview.push(s)
      }
    } else {
      // Already in `review`: remain in `review` until explicit manual completion or user reply.
      const replyChanged = replyHash !== old.lastReplyHash && s.lastAssistantMessage.trim() !== ''
      record = {
        ...old,
        bucket: 'review',
        lastRawState: 'done',
        lastUpdatedAt: s.updatedAt,
        lastReplyHash: replyHash,
        reviewSinceAt: replyChanged ? options.now : (old.reviewSinceAt ?? (s.updatedAt > 0 ? s.updatedAt : options.now)),
        ...clearPendingFields(),
        ...promptMeta,
        lastSeenAt: options.now
      }
    }

    nextRecords[s.id] = record
  }

  for (const [id, rec] of Object.entries(prev.records)) {
    if (liveIds.has(id)) continue
    if (options.now - rec.lastSeenAt <= PRUNE_AFTER_MS) {
      nextRecords[id] = rec
    }
  }

  return {
    store: {
      version: 1,
      bootstrapped: prev.bootstrapped || sessions.length > 0,
      delegationMigrationV3: Boolean(prev.delegationMigrationV3 || sessions.length > 0),
      records: nextRecords
    },
    newlyInReview
  }
}

export function markCardDone(
  prevInput: PersistedReviewStore,
  session: LiveSession,
  now: number
): PersistedReviewStore {
  const prev = normalizeStore(prevInput)
  const replyHash = hashText(session.lastAssistantMessage)
  const existing = prev.records[session.id]
  const nextRecord: StoredSessionRecord = {
    id: session.id,
    bucket: 'done',
    lastRawState: session.rawState,
    lastUpdatedAt: session.updatedAt,
    lastReplyHash: replyHash,
    reviewSinceAt: null,
    completedAt: now,
    completedTurnAt: session.updatedAt,
    completedReplyHash: replyHash,
    ...clearPendingFields(),
    lastPromptHash: session.prompt?.trim() ? hashText(session.prompt) : (existing?.lastPromptHash ?? null),
    pendingHumanTurn: false,
    manualReopenAt: null,
    lastSeenAt: now
  }
  return {
    ...prev,
    bootstrapped: true,
    records: {
      ...prev.records,
      [session.id]: existing ? { ...existing, ...nextRecord } : nextRecord
    }
  }
}

export function reopenCardToReview(
  prevInput: PersistedReviewStore,
  session: LiveSession,
  now: number
): PersistedReviewStore {
  const prev = normalizeStore(prevInput)
  const replyHash = hashText(session.lastAssistantMessage)
  const existing = prev.records[session.id]
  const nextRecord: StoredSessionRecord = {
    id: session.id,
    bucket: 'review',
    lastRawState: session.rawState,
    lastUpdatedAt: session.updatedAt,
    lastReplyHash: replyHash,
    reviewSinceAt: now,
    completedAt: null,
    completedTurnAt: null,
    completedReplyHash: null,
    ...clearPendingFields(),
    lastPromptHash: session.prompt?.trim() ? hashText(session.prompt) : (existing?.lastPromptHash ?? null),
    lastHumanPromptAt: now,
    pendingHumanTurn: true,
    manualReopenAt: now,
    lastSeenAt: now
  }
  return {
    ...prev,
    bootstrapped: true,
    records: {
      ...prev.records,
      [session.id]: existing ? { ...existing, ...nextRecord } : nextRecord
    }
  }
}

/** Mark a review/待审查 card 已阅: acknowledged but not signed off, recoverable any time. */
export function markCardRead(
  prevInput: PersistedReviewStore,
  session: LiveSession,
  now: number
): PersistedReviewStore {
  const prev = normalizeStore(prevInput)
  const replyHash = hashText(session.lastAssistantMessage)
  const existing = prev.records[session.id]
  const nextRecord: StoredSessionRecord = {
    ...(existing || { id: session.id }),
    id: session.id,
    bucket: 'read',
    lastRawState: session.rawState,
    lastUpdatedAt: session.updatedAt,
    lastReplyHash: replyHash,
    reviewSinceAt: existing?.reviewSinceAt ?? null,
    readAt: now,
    completedAt: null,
    completedTurnAt: null,
    completedReplyHash: null,
    ...clearPendingFields(),
    lastPromptHash: session.prompt?.trim() ? hashText(session.prompt) : (existing?.lastPromptHash ?? null),
    pendingHumanTurn: false,
    manualReopenAt: null,
    lastSeenAt: now
  }
  return {
    ...prev,
    bootstrapped: true,
    records: { ...prev.records, [session.id]: nextRecord }
  }
}

/** Move a 已阅 card back to 待审查. */
export function unreadCardToReview(
  prevInput: PersistedReviewStore,
  session: LiveSession,
  now: number
): PersistedReviewStore {
  const prev = normalizeStore(prevInput)
  const replyHash = hashText(session.lastAssistantMessage)
  const existing = prev.records[session.id]
  const nextRecord: StoredSessionRecord = {
    ...(existing || { id: session.id }),
    id: session.id,
    bucket: 'review',
    lastRawState: session.rawState,
    lastUpdatedAt: session.updatedAt,
    lastReplyHash: replyHash,
    reviewSinceAt: now,
    readAt: null,
    completedAt: null,
    completedTurnAt: null,
    completedReplyHash: null,
    ...clearPendingFields(),
    lastPromptHash: session.prompt?.trim() ? hashText(session.prompt) : (existing?.lastPromptHash ?? null),
    pendingHumanTurn: true,
    manualReopenAt: now,
    lastSeenAt: now
  }
  return {
    ...prev,
    bootstrapped: true,
    records: { ...prev.records, [session.id]: nextRecord }
  }
}

/**
 * Optimistically moves a session to `working` after quick-reply while preserving
 * the pre-reply `session.updatedAt` and reply hash so a stale poll cannot bounce it back.
 */
export function markCardWorking(
  prevInput: PersistedReviewStore,
  originalSession: LiveSession,
  now: number
): PersistedReviewStore {
  const prev = normalizeStore(prevInput)
  const baseReplyHash = hashText(originalSession.lastAssistantMessage)
  const existing = prev.records[originalSession.id]
  const nextRecord: StoredSessionRecord = {
    id: originalSession.id,
    bucket: 'working',
    lastRawState: 'working',
    lastUpdatedAt: now,
    lastReplyHash: baseReplyHash,
    reviewSinceAt: existing?.reviewSinceAt ?? null,
    completedAt: null,
    completedTurnAt: null,
    completedReplyHash: null,
    pendingReplyAt: now,
    pendingBaseUpdatedAt: originalSession.updatedAt,
    pendingBaseReplyHash: baseReplyHash,
    waitingForChildren: false,
    waitingChildrenBaseUpdatedAt: null,
    waitingChildrenBaseReplyHash: null,
    childrenClearedAt: null,
    lastPromptHash: originalSession.prompt?.trim() ? hashText(originalSession.prompt) : (existing?.lastPromptHash ?? null),
    lastHumanPromptAt: now,
    pendingHumanTurn: true,
    agentDelegatedPromptHash: null,
    manualReopenAt: null,
    lastSeenAt: now
  }
  return {
    ...prev,
    bootstrapped: true,
    records: {
      ...prev.records,
      [originalSession.id]: existing ? { ...existing, ...nextRecord } : nextRecord
    }
  }
}

export function buildCards(
  store: PersistedReviewStore,
  sessions: readonly LiveSession[],
  hiddenWorkspaces: readonly string[]
): { cards: ReviewCard[]; workspaces: WorkspaceOption[]; counts: { review: number; working: number; done: number; read: number } } {
  const cards: ReviewCard[] = []
  const wsMap = new Map<string, WorkspaceOption>()

  for (const s of sessions) {
    if (isWorkspaceHidden(s.workspace, hiddenWorkspaces)) continue
    const rec = store.records[s.id]
    const activeChildCount = s.activeChildCount ?? 0
    const bucket: ReviewBucket = rec
      ? rec.bucket
      : s.rawState === 'working' || activeChildCount > 0
        ? 'working'
        : 'review'
    const needsDecision = s.rawState === 'blocked' || s.rawState === 'waiting'
    const waitingForChildren = bucket === 'working' && (activeChildCount > 0 || Boolean(rec?.waitingForChildren))
    const delegatedReviewerName =
      bucket === 'working' && !rec?.pendingHumanTurn ? s.delegatedReviewerName : undefined
    cards.push({
      id: s.id,
      kind: s.kind,
      agent: s.agent,
      rawState: s.rawState,
      bucket,
      needsDecision,
      activeChildCount,
      waitingForChildren,
      ...(delegatedReviewerName ? { delegatedReviewerName } : {}),
      worktreeId: s.worktreeId,
      workspace: s.workspace,
      repo: s.repo,
      paneKey: s.paneKey,
      title: s.title || s.workspace || '未命名对话',
      replyPreview: compactReply(s.lastAssistantMessage, 400),
      updatedAt: s.updatedAt,
      reviewSinceAt: rec?.reviewSinceAt ?? null,
      completedAt: rec?.completedAt ?? null,
      readAt: rec?.readAt ?? null
    })

    const ws = wsMap.get(s.workspace) ?? {
      name: s.workspace,
      repo: s.repo,
      reviewCount: 0,
      workingCount: 0
    }
    if (bucket === 'review') ws.reviewCount += 1
    if (bucket === 'working') ws.workingCount += 1
    wsMap.set(s.workspace, ws)
  }

  cards.sort((a, b) => {
    if (a.bucket === 'review' && b.bucket === 'review') {
      if (a.needsDecision !== b.needsDecision) {
        return a.needsDecision ? -1 : 1
      }
      return (b.reviewSinceAt ?? b.updatedAt) - (a.reviewSinceAt ?? a.updatedAt)
    }
    return b.updatedAt - a.updatedAt
  })

  const workspaces = [...wsMap.values()].sort((a, b) => {
    if (b.reviewCount !== a.reviewCount) return b.reviewCount - a.reviewCount
    if (b.workingCount !== a.workingCount) return b.workingCount - a.workingCount
    return a.name.localeCompare(b.name, 'zh-Hans-CN')
  })

  const counts = { review: 0, working: 0, done: 0, read: 0 }
  for (const c of cards) counts[c.bucket] = (counts[c.bucket] || 0) + 1

  return { cards, workspaces, counts }
}
