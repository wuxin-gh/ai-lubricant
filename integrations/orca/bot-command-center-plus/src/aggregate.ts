// Pure aggregation: turn live sessions + raw worktrees into «project» cards, per-owner stats, and
// the session lists the panel draws. No Node I/O so it is deterministic and unit-testable.
import type {
  BotItem,
  CardStats,
  ProjectGroup,
  ProjectItem,
  RawAgentState,
  ReviewCard,
  SessionListItem,
  LiveSession
} from './protocol'
import type { RawPsWorktree } from './orcaCli'

/** A project is any ordinary git worktree whose repo is not the special `Bots` folder-repo. */
export function isProjectWorktree(w: RawPsWorktree): boolean {
  const repo = typeof w.repo === 'string' ? w.repo.trim() : ''
  if (!repo || repo === 'Bots') return false
  if (w.isArchived) return false
  // Folder workspaces are not git projects.
  if (w.workspaceKind === 'folder-workspace') return false
  return true
}

function projectItemFromWorktree(w: RawPsWorktree): ProjectItem | null {
  const id = (w.worktreeId || '').trim()
  if (!id) return null
  const repo = (w.repo || '').trim()
  const name = (w.displayName || w.path || id).trim()
  const hostLabel = (w.hostId && w.hostId !== 'local' ? w.hostId : w.sourceHost && w.sourceHost !== 'local' ? w.sourceHost : '本机')
  const branchRaw = w.branch && w.branch.trim() ? w.branch.trim().replace(/^refs\/heads\//, '') : null
  return {
    id,
    name,
    repo,
    path: (w.path || '').trim(),
    branch: branchRaw,
    workspaceId: id,
    hostLabel,
    isRemote: hostLabel !== '本机',
    agentsCount: Array.isArray(w.agents) ? w.agents.length : 0
  }
}

/** Group ordinary git worktrees into one「项目」section per repository. */
export function buildProjectGroups(worktrees: readonly RawPsWorktree[]): ProjectGroup[] {
  const byRepo = new Map<string, ProjectItem[]>()
  const seen = new Set<string>()
  for (const w of worktrees) {
    if (!isProjectWorktree(w)) continue
    const item = projectItemFromWorktree(w)
    if (!item || seen.has(item.id)) continue
    seen.add(item.id)
    const list = byRepo.get(item.repo) ?? []
    list.push(item)
    byRepo.set(item.repo, list)
  }
  return [...byRepo.entries()]
    .map(([repo, items]) => ({
      repo,
      name: repo,
      items: items.sort((a, b) => a.name.localeCompare(b.name, 'zh-Hans-CN'))
    }))
    .sort((a, b) => a.name.localeCompare(b.name, 'zh-Hans-CN'))
}

/** Builds every card's owner key. `bot:<name>` for Bot sessions, `project:<worktreeId>` otherwise. */
export interface OwnerMaps {
  ownerBySessionId: Record<string, string>
  /** worktreeId → owner key (so a review card or session can be routed to its project card). */
  ownerByWorktreeId: Record<string, string>
}

export function computeOwnerMaps(
  sessions: readonly LiveSession[],
  projectGroups: readonly ProjectGroup[]
): OwnerMaps {
  const projectWtIds = new Set<string>()
  for (const g of projectGroups) for (const it of g.items) projectWtIds.add(it.id)

  const ownerBySessionId: Record<string, string> = {}
  const ownerByWorktreeId: Record<string, string> = {}
  for (const s of sessions) {
    const wtId = (s.worktreeId || '').trim()
    const botName = (s.botName || '').trim()
    // A genuine git project worktree owns its sessions even if it also carries a `bot` field
    // (a Bot can create child git worktrees). Project membership is checked first.
    if (wtId && projectWtIds.has(wtId)) {
      ownerBySessionId[s.id] = `project:${wtId}`
      ownerByWorktreeId[wtId] = `project:${wtId}`
      continue
    }
    if (botName) {
      ownerBySessionId[s.id] = `bot:${botName}`
      continue
    }
    // Unclaimed session (e.g. an orphan worktree): keep it visible under a synthetic owner so the
    // totals never silently drop a live review card.
    if (wtId) {
      ownerBySessionId[s.id] = `project:${wtId}`
      ownerByWorktreeId[wtId] = `project:${wtId}`
    } else {
      ownerBySessionId[s.id] = `other:${(s.workspace || '未分组').trim()}`
    }
  }
  return { ownerBySessionId, ownerByWorktreeId }
}

export function emptyStats(): CardStats {
  return { reviewCount: 0, sessionCount: 0 }
}

/** Per-owner session and review counts. Review counts come from the review store's cards. */
export function buildOwnerStats(
  sessions: readonly LiveSession[],
  reviewCards: readonly ReviewCard[],
  maps: OwnerMaps
): Record<string, CardStats> {
  const stats: Record<string, CardStats> = {}
  const bump = (owner: string, field: keyof CardStats): void => {
    const s = stats[owner] ?? emptyStats()
    s[field] += 1
    stats[owner] = s
  }
  for (const s of sessions) {
    const owner = maps.ownerBySessionId[s.id]
    if (owner) bump(owner, 'sessionCount')
  }
  for (const c of reviewCards) {
    if (c.bucket !== 'review') continue
    const owner = maps.ownerBySessionId[c.id]
    if (owner) bump(owner, 'reviewCount')
  }
  return stats
}

function toSessionListItem(card: ReviewCard): SessionListItem {
  return {
    id: card.id,
    kind: card.kind,
    agent: card.agent,
    rawState: card.rawState,
    bucket: card.bucket,
    needsDecision: card.needsDecision,
    title: card.title,
    workspace: card.workspace,
    updatedAt: card.updatedAt,
    replyPreview: card.replyPreview
  }
}

/** Group session list rows by owner. Cards already carry bucket/state, so one card per session. */
export function buildSessionsByOwner(
  reviewCards: readonly ReviewCard[],
  maps: OwnerMaps
): Record<string, SessionListItem[]> {
  const out: Record<string, SessionListItem[]> = {}
  for (const c of reviewCards) {
    const owner = maps.ownerBySessionId[c.id]
    if (!owner) continue
    const list = out[owner] ?? []
    list.push(toSessionListItem(c))
    out[owner] = list
  }
  for (const key of Object.keys(out)) {
    out[key].sort((a, b) => b.updatedAt - a.updatedAt)
  }
  return out
}

/** The bot's stats: fall back to zero so every Bot card shows two numbers even with no sessions. */
export function statsForBot(stats: Record<string, CardStats>, botName: string): CardStats {
  return stats[`bot:${botName}`] ?? emptyStats()
}

export function statsForProject(stats: Record<string, CardStats>, projectId: string): CardStats {
  return stats[`project:${projectId}`] ?? emptyStats()
}

/** Sum of all review-bucket cards (the「所有待审」badge). */
export function countReviewCards(reviewCards: readonly ReviewCard[]): number {
  let n = 0
  for (const c of reviewCards) if (c.bucket === 'review') n += 1
  return n
}

/** Map a bot's main agent state to the BotStatus vocabulary (blocked/waiting both mean «waiting»). */
export function reviewStateLabel(card: ReviewCard): { label: string; tone: 'danger' | 'warning' | 'accent' | 'neutral' } {
  if (card.needsDecision) return { label: '需你拍板', tone: 'danger' }
  if (card.bucket === 'working') return { label: '进行中', tone: 'accent' }
  if (card.bucket === 'review') return { label: '待审查', tone: 'warning' }
  return { label: '已完成', tone: 'neutral' }
}

/** A Bot/Project status label from its raw agent states and review stats. */
export function ownerStatusLabel(
  stats: CardStats,
  rawStates: readonly RawAgentState[]
): '待审查' | '进行中' | '空闲' {
  if (stats.reviewCount > 0) return '待审查'
  if (rawStates.some((s) => s === 'working' || s === 'blocked' || s === 'waiting')) return '进行中'
  return '空闲'
}

/** Small helper used by bot status summaries in the panel/tests. */
export function botNamesFromItems(items: readonly BotItem[]): string[] {
  return items.map((b) => b.name)
}
