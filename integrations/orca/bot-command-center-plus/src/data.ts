// Pure data parsing, status inference, and two-tier grouping logic.
// Kept free of Node I/O so it is fast, deterministic, and directly testable.

import type {
  BotChatItem,
  BotGroup,
  BotGroupMemberSession,
  BotItem,
  BotStatus,
  BotsSnapshot,
  CustomGroupConfig,
  HostNodeInfo,
  StatusCounts
} from './protocol'

export interface RawBotEntry {
  id: string
  name: string
  agent: string
  paused: boolean
  specialty: string
  host: string
  hostLabel: string
  chatsCount: number
  hasHomeChat: boolean
}

export interface LocalBotMeta {
  id?: string
  name?: string
  agent?: string
  avatar?: string
  avatarColor?: string
  avatarDataUrl?: string
  avatarKey?: string
}

export interface WorktreeAgentRecord {
  state?: string | null
  mainAgent?: { state?: string | null } | null
  conversationName?: string | null
  taskTitle?: string | null
  displayName?: string | null
  activity?: { status?: string | null; title?: string | null } | null
  updatedAt?: number | null
}

export interface WorktreeRecord {
  // The CLI invocation is scoped to this environment. A paired server reports
  // its own folders with hostId "local", just like the desktop does.
  sourceHost?: string
  workspaceKind?: string | null
  worktreeId?: string
  folderWorkspaceId?: string | null
  bot?: string | null
  botId?: string | null
  botHome?: boolean
  isArchived?: boolean
  hostId?: string | null
  environment?: { id?: string | null; name?: string | null } | null
  address?: { environment?: string; worktree?: string } | null
  addressUnavailable?: string | null
  status?: string | null
  unread?: boolean
  lastActivityAt?: number | null
  agents?: WorktreeAgentRecord[]
}

export interface LiveAgentSignal {
  title?: string | null
  workspaceId?: string | null
  state: 'working' | 'blocked' | 'waiting' | 'done'
  receivedAt?: number
}

export interface DbBotGroupRow {
  id: string
  record: string
}

export interface DbBotGroupSidebarRow {
  group_id: string
  latest: string | null
}

interface GroupMemberRef {
  key: string
  host?: string
  remoteOnly?: boolean
  idOnly?: boolean
}

export interface ParsedDbGroup {
  id: string
  rawId: string
  name: string
  icon: string
  host: string
  folder: string | null
  folderWorkspaceId: string | null
  memberKeys: string[]
  /** Keep the host and the identity together. Older readers only supplied memberKeys. */
  members?: GroupMemberRef[]
  memberSessions: BotGroupMemberSession[]
  latestPreview: string | null
  latestAuthor: string | null
  lastActivityAt: number | null
}

const AVATAR_PALETTE = [
  'rgba(91, 140, 255, 0.20)',
  'rgba(245, 158, 11, 0.20)',
  'rgba(34, 197, 94, 0.18)',
  'rgba(168, 85, 247, 0.20)',
  'rgba(56, 189, 248, 0.18)',
  'rgba(236, 72, 153, 0.18)',
  'rgba(99, 102, 241, 0.22)',
  'rgba(20, 184, 166, 0.18)'
]

const FALLBACK_EMOJIS = ['🤖', '⚡', '🧭', '✨', '📡', '🛠️', '🧠', '🚀', '💬', '🎨']

function hashString(input: string): number {
  let h = 0
  for (let i = 0; i < input.length; i += 1) {
    h = (h * 31 + input.charCodeAt(i)) >>> 0
  }
  return h
}

export const DEFAULT_MASCOT_BG_COLOR = '#b3dbf4'

export const GROUP_MEMBER_PROXY_SESSION_PREFIX = 'bot-group-member-'

export function isGroupMemberProxySessionId(sessionId: string | null | undefined): boolean {
  return typeof sessionId === 'string' && sessionId.trim().replace(/^chat:/, '').startsWith(GROUP_MEMBER_PROXY_SESSION_PREFIX)
}

export function isGroupProxyPrompt(text: string | null | undefined): boolean {
  return typeof text === 'string' && /^You are responding in the shared group\s+"/i.test(text.trim())
}

export function isBotGroupProxyChat(chat: { id?: string | null; lastAsked?: string | null } | null | undefined): boolean {
  if (!chat) return false
  return isGroupMemberProxySessionId(chat.id) || isGroupProxyPrompt(chat.lastAsked)
}

export function parseMascotId(avatar: string | null | undefined): string | null {
  if (!avatar || typeof avatar !== 'string') return null
  const match = avatar.trim().match(/^mascot:([A-Za-z0-9_-]+)$/)
  return match ? match[1] : null
}

export function isHexColor(value: string | null | undefined): value is string {
  return typeof value === 'string' && /^#[0-9a-fA-F]{6}$/.test(value.trim())
}

export function deriveBotVisual(name: string, avatar: string | null, specialty: string): { emoji: string; accentColor: string } {
  const text = `${name} ${specialty}`.toLowerCase()
  let emoji = ''

  if (/设计|design|原型|ui|ux/.test(text)) emoji = '🎨'
  else if (/开发|dev|代码|工程|code/.test(text)) emoji = '⚡'
  else if (/视频|采集|剪辑|影视/.test(text)) emoji = '📹'
  else if (/精读|阅读|文章|书籍/.test(text)) emoji = '📖'
  else if (/开源|github|周榜/.test(text)) emoji = '🚀'
  else if (/降噪|音频|播客/.test(text)) emoji = '🔇'
  else if (/微信|群聊|聊天|社群/.test(text)) emoji = '💬'
  else if (/宠物|学习|英语/.test(text)) emoji = '🐾'
  else if (/热点|追踪|资讯|雷达|新闻/.test(text)) emoji = '📡'
  else if (/插件|plugin/.test(text)) emoji = '✨'
  else if (/人生|规划|战略/.test(text)) emoji = '🧭'
  else if (/内容|爆款|ip|写作/.test(text)) emoji = '✍️'
  else if (/发布|运营/.test(text)) emoji = '📣'
  else if (/实验|测试|test/.test(text)) emoji = '🧪'
  else {
    emoji = FALLBACK_EMOJIS[hashString(avatar || name) % FALLBACK_EMOJIS.length]
  }

  const accentColor = AVATAR_PALETTE[hashString(name || avatar || 'bot') % AVATAR_PALETTE.length]
  return { emoji, accentColor }
}

export function deriveShortName(name: string): string {
  const trimmed = name.trim()
  if (trimmed.length <= 7) return trimmed
  return `${trimmed.slice(0, 6)}…`
}

function readCliResult(rawJson: string): Record<string, unknown> | null {
  let parsed: unknown
  try {
    parsed = JSON.parse(rawJson)
  } catch {
    return null
  }
  if (!parsed || typeof parsed !== 'object') return null
  const obj = parsed as Record<string, unknown>
  if (obj.ok === false) return null
  return obj.result && typeof obj.result === 'object' ? obj.result as Record<string, unknown> : obj
}

export function parseBotRosterJson(rawJson: string, scopedHost?: string): { bots: RawBotEntry[]; unreachableHosts: string[] } | null {
  const result = readCliResult(rawJson)
  if (!Array.isArray(result?.bots)) return null

  const entries: RawBotEntry[] = []
  for (const item of result.bots) {
    if (!item || typeof item !== 'object') continue
    const b = item as Record<string, unknown>
    // On --environment the server's own Bots have no routing metadata.
    // Never rebind a forwarded Bot or a synthetic name-only identity to it.
    if (scopedHost && (b.server != null || b.client != null || typeof b.id !== 'string' || !b.id.trim())) continue
    const name = typeof b.name === 'string' ? b.name.trim() : ''
    if (!name) continue
    const id = typeof b.id === 'string' && b.id.trim() ? b.id.trim() : `name:${name}`
    const agent = typeof b.agent === 'string' && b.agent.trim() ? b.agent.trim() : 'unknown'
    const paused = Boolean(b.paused)
    const specialty = typeof b.specialty === 'string' ? b.specialty.trim() : ''
    const server = b.server && typeof b.server === 'object' ? (b.server as Record<string, unknown>) : null
    const remoteHost = server && typeof server.on === 'string' && server.on.trim() ? server.on.trim() : ''
    const remoteLabel = server && typeof server.name === 'string' && server.name.trim() ? server.name.trim() : remoteHost
    const host = scopedHost || remoteHost || 'local'
    const hostLabel = scopedHost || (remoteHost ? remoteLabel : '本机')
    const chatsObj = b.chats && typeof b.chats === 'object' ? (b.chats as Record<string, unknown>) : null
    const chatsCount = chatsObj && typeof chatsObj.count === 'number' && Number.isFinite(chatsObj.count) ? chatsObj.count : 1
    const hasHomeChat = chatsObj && typeof chatsObj.home === 'boolean' ? chatsObj.home : true

    entries.push({
      id,
      name,
      agent,
      paused,
      specialty,
      host,
      hostLabel,
      chatsCount,
      hasHomeChat
    })
  }
  if (!scopedHost && result.bots.length && !entries.length) return null
  return { bots: entries, unreachableHosts: parseUnreachableHosts(result.unreachable) }
}

export function parseBotListJson(rawJson: string): RawBotEntry[] {
  return parseBotRosterJson(rawJson)?.bots ?? []
}

function parseUnreachableHosts(list: unknown): string[] {
  if (!Array.isArray(list)) return []
  const names: string[] = []
  for (const item of list) {
    if (typeof item === 'string' && item.trim()) {
      names.push(item.trim())
    } else if (item && typeof item === 'object') {
      const host = item as Record<string, unknown>
      const name = [host.on, host.name, host.id].find((s): s is string => typeof s === 'string' && !!s.trim())
      if (name) names.push(name.trim())
    }
  }
  return Array.from(new Set(names.filter((name) => name !== 'local')))
}

export function parseUnreachableHostsJson(rawJson: string): string[] {
  return parseUnreachableHosts(readCliResult(rawJson)?.unreachable)
}

export function normalizeFolderWorkspaceSelector(raw: string | null | undefined): string | null {
  if (typeof raw !== 'string') return null
  const id = raw.trim().replace(/^folder:/, '')
  if (!/^[a-zA-Z0-9_-]+$/.test(id) || isGroupMemberProxySessionId(id)) return null
  return `folder:${id}`
}

type BotIdentity = { name: string; host: string; id?: string }

export function matchesBotWorktree(bot: BotIdentity, w: WorktreeRecord): boolean {
  if (w.sourceHost && w.sourceHost !== bot.host) return false
  if (!w.bot || w.bot !== bot.name) return false
  if (w.botId && w.botId !== bot.id) return false
  const envName = typeof w.environment?.name === 'string' ? w.environment.name.trim() : ''
  const envId = typeof w.environment?.id === 'string' ? w.environment.id.trim() : ''
  if (bot.host === 'local') {
    if (envName && envName !== 'local') return false
    if (envId && envId !== 'local') return false
    return !w.hostId || w.hostId === 'local'
  }
  if (envName === 'local' || envId === 'local') return false
  if (envName || envId) {
    if (envName !== bot.host && envId !== bot.host && `runtime:${envId}` !== bot.host) return false
    return !w.hostId || w.hostId === 'local' || w.hostId === bot.host ||
      (!!envId && (w.hostId === envId || w.hostId === `runtime:${envId}`))
  }
  return w.hostId === bot.host || (w.sourceHost === bot.host && (!w.hostId || w.hostId === 'local'))
}

export function findBotHomeFolderWorkspaceId(
  bot: BotIdentity,
  worktrees: readonly WorktreeRecord[]
): string | null {
  const homes = worktrees.filter((w) => w.botHome === true && !w.isArchived && matchesBotWorktree(bot, w))
  if (homes.length !== 1) return null
  const home = homes[0]
  if (home.workspaceKind && home.workspaceKind !== 'folder-workspace') return null
  if (home.addressUnavailable || home.address === null) return null
  if (!home.workspaceKind && !home.folderWorkspaceId &&
    !(typeof home.worktreeId === 'string' && home.worktreeId.startsWith('folder:'))) return null
  const selector = normalizeFolderWorkspaceSelector(home.folderWorkspaceId ?? home.worktreeId)
  if (!selector || (home.worktreeId && normalizeFolderWorkspaceSelector(home.worktreeId) !== selector)) return null
  if (home.address && home.address.worktree !== selector) return null
  if (home.address?.environment && home.address.environment !== (home.environment?.id || bot.host)) return null
  if (worktrees.some((w) => w !== home && normalizeFolderWorkspaceSelector(w.folderWorkspaceId ?? w.worktreeId) === selector)) {
    return null
  }
  // Bot and group snapshots use bare folder IDs. Only the Host API takes a selector.
  return selector.slice('folder:'.length)
}

export function parseBotListText(text: string): RawBotEntry[] {
  const entries: RawBotEntry[] = []
  const blocks = text.split(/\r?\n\r?\n+/).map((b) => b.trim()).filter(Boolean)

  for (const block of blocks) {
    const lines = block.split(/\r?\n/)
    const header = lines[0] ?? ''
    const headerMatch = header.match(/^"bot:([^"]+)"\s+\(([^)]+)\)(?:\s+id address:\s+bot:(\S+))?/)
    if (!headerMatch) continue

    const name = headerMatch[1].trim()
    const metaTokens = headerMatch[2].split(',').map((t) => t.trim().toLowerCase())
    const agent = metaTokens[0] || 'unknown'
    const paused = metaTokens.includes('paused')
    const id = headerMatch[3]?.trim() || `name:${name}`

    let host = 'local'
    let hostLabel = '本机'
    let specialty = ''
    let chatsCount = 1
    let hasHomeChat = true

    for (const line of lines.slice(1)) {
      const trimmed = line.trim()
      const onMatch = trimmed.match(/^On:\s+"([^"]+)"/)
      if (onMatch) {
        host = onMatch[1].trim()
        hostLabel = host
        continue
      }
      const forMatch = trimmed.match(/^For:\s+"(.*)"$/)
      if (forMatch) {
        specialty = forMatch[1].trim()
        continue
      }
      const chatsMatch = trimmed.match(/^Chats:\s+(\d+)/)
      if (chatsMatch) {
        chatsCount = Number.parseInt(chatsMatch[1], 10) || 1
        hasHomeChat = /Home/i.test(trimmed)
      }
    }

    entries.push({
      id,
      name,
      agent,
      paused,
      specialty,
      host,
      hostLabel,
      chatsCount,
      hasHomeChat
    })
  }
  return entries
}

export function parseBotRosterText(text: string) {
  const bots = parseBotListText(text)
  // Arbitrary CLI output (including an error on stdout) is not a confirmed empty list.
  if (!bots.length && !/^No bots(?: on this computer)?\.(?:\r?\n|$)/.test(text.trim())) return null
  const offline = text.matchAll(/^"([^"\r\n]+)": not reachable now, so its bots aren't listed\.\r?$/gm)
  return { bots, unreachableHosts: parseUnreachableHosts(Array.from(offline, (m) => m[1])) }
}

export function parseWorktreePageJson(rawJson: string, sourceHost?: string) {
  const result = readCliResult(rawJson)
  if (!Array.isArray(result?.worktrees)) return null
  const worktrees: WorktreeRecord[] = result.worktrees
    .filter((w) => w && typeof w === 'object')
    .map((w) => sourceHost ? { ...w, sourceHost } : w)
  const totalCount = typeof result.totalCount === 'number' && Number.isSafeInteger(result.totalCount) ? result.totalCount : 0
  return { worktrees, truncated: result.truncated === true, totalCount }
}

export function parseWorktreePsJson(rawJson: string, sourceHost?: string): WorktreeRecord[] {
  return parseWorktreePageJson(rawJson, sourceHost)?.worktrees ?? []
}

export function parseBotChatsJson(rawJson: string): BotChatItem[] {
  const result = readCliResult(rawJson)
  const chats = Array.isArray(result?.chats) ? result.chats : []

  const items: BotChatItem[] = []
  for (const raw of chats) {
    if (!raw || typeof raw !== 'object') continue
    const c = raw as Record<string, unknown>
    const id = typeof c.id === 'string' ? c.id.trim() : ''
    if (!id) continue
    const home = Boolean(c.home)
    const closed = Boolean(c.closed)
    const rawTitle = typeof c.title === 'string' && c.title.trim() ? c.title.trim() : ''
    const title = rawTitle || (home ? 'Home Chat' : `会话 ${id.slice(0, 8)}`)
    const lastActivityAt = typeof c.lastActivityAt === 'number' && Number.isFinite(c.lastActivityAt) ? c.lastActivityAt : null
    const lastAsked = typeof c.lastAsked === 'string' && c.lastAsked.trim() ? c.lastAsked.trim() : null
    const lastSaid = typeof c.lastSaid === 'string' && c.lastSaid.trim() ? c.lastSaid.trim() : null

    // Exclude internal group-member proxy sessions so single-bot chats never masquerade as group rooms.
    if (isBotGroupProxyChat({ id, lastAsked })) continue

    items.push({
      id,
      title,
      home,
      closed,
      lastActivityAt,
      lastAsked,
      lastSaid
    })
  }

  items.sort((a, b) => {
    if (a.home !== b.home) return a.home ? -1 : 1
    return (b.lastActivityAt ?? 0) - (a.lastActivityAt ?? 0)
  })

  return items
}

export function parseDbBotGroups(
  rows: readonly DbBotGroupRow[],
  sidebarRows: readonly DbBotGroupSidebarRow[] = []
): ParsedDbGroup[] {
  const sidebarByGroupId = new Map<string, { authorName: string | null; text: string | null; at: number | null }>()
  for (const sRow of sidebarRows) {
    if (!sRow || typeof sRow.group_id !== 'string' || typeof sRow.latest !== 'string') continue
    try {
      const parsed = JSON.parse(sRow.latest) as Record<string, unknown>
      if (!parsed || typeof parsed !== 'object') continue
      const authorName = typeof parsed.authorName === 'string' && parsed.authorName.trim() ? parsed.authorName.trim() : null
      const rawText = typeof parsed.text === 'string' ? parsed.text.replace(/\s+/g, ' ').trim() : ''
      const text = rawText ? rawText.slice(0, 120) : null
      const at = typeof parsed.at === 'number' && Number.isFinite(parsed.at) ? parsed.at : null
      sidebarByGroupId.set(sRow.group_id, { authorName, text, at })
    } catch {
      // Ignore malformed sidebar latest JSON.
    }
  }

  const groups: ParsedDbGroup[] = []
  for (const row of rows) {
    if (!row || typeof row.id !== 'string' || typeof row.record !== 'string') continue
    let parsed: unknown
    try {
      parsed = JSON.parse(row.record)
    } catch {
      continue
    }
    if (!parsed || typeof parsed !== 'object') continue
    const rec = parsed as Record<string, unknown>
    const rawId = (typeof rec.id === 'string' && rec.id.trim()) || row.id
    const name =
      (typeof rec.name === 'string' && rec.name.trim()) ||
      (typeof rec.title === 'string' && rec.title.trim()) ||
      rawId
    const icon = typeof rec.icon === 'string' && rec.icon.trim() ? rec.icon.trim() : '👥'
    const host = typeof rec.hostId === 'string' && rec.hostId.trim() ? rec.hostId.trim() : 'local'
    const folder = typeof rec.folder === 'string' && rec.folder.trim() ? rec.folder.trim() : null
    const folderWorkspaceId =
      typeof rec.folderWorkspaceId === 'string' && rec.folderWorkspaceId.trim() ? rec.folderWorkspaceId.trim() : null

    const members: GroupMemberRef[] = []
    const memberSessions: BotGroupMemberSession[] = []
    const seenSessions = new Set<string>()
    const collect = (arr: unknown, defaultHost?: string, remoteOnly = false): void => {
      if (!Array.isArray(arr)) return
      for (const item of arr) {
        if (typeof item === 'string' && item.trim()) {
          members.push({ key: item.trim(), host: defaultHost, remoteOnly })
        } else if (item && typeof item === 'object') {
          const m = item as Record<string, unknown>
          const botId = typeof m.botId === 'string' && m.botId.trim() ? m.botId.trim() : ''
          const id = typeof m.id === 'string' && m.id.trim() ? m.id.trim() : ''
          const sessionId = typeof m.sessionId === 'string' && m.sessionId.trim() ? m.sessionId.trim() : ''
          const mHost =
            (typeof m.hostId === 'string' && m.hostId.trim()) ||
            (typeof m.host === 'string' && m.host.trim()) ||
            (typeof m.on === 'string' && m.on.trim()) ||
            (typeof m.environmentId === 'string' && m.environmentId.trim()) ||
            defaultHost
          const targetBotId = botId || id
          const key = targetBotId || (typeof m.name === 'string' && m.name.trim()) ||
            (typeof m.bot === 'string' && m.bot.trim()) || (typeof m.botName === 'string' && m.botName.trim())
          if (key) members.push({ key, host: mHost, remoteOnly, idOnly: !!targetBotId })
          if (targetBotId && sessionId) {
            const dedupeKey = JSON.stringify([mHost, targetBotId, sessionId])
            if (!seenSessions.has(dedupeKey)) {
              seenSessions.add(dedupeKey)
              const entry: BotGroupMemberSession = { botId: targetBotId, sessionId }
              if (mHost && mHost !== 'local') entry.host = mHost
              memberSessions.push(entry)
            }
          }
        }
      }
    }
    collect(rec.members, host)
    collect(rec.botIds, host)
    collect(rec.remoteMembers, undefined, true)

    const latest = sidebarByGroupId.get(rawId) ?? sidebarByGroupId.get(row.id)
    groups.push({
      id: `db:${rawId}`,
      rawId,
      name,
      icon,
      host,
      folder,
      folderWorkspaceId,
      memberKeys: Array.from(new Set(members.map((m) => m.key))),
      members,
      memberSessions,
      latestPreview: latest?.text ?? null,
      latestAuthor: latest?.authorName ?? null,
      lastActivityAt: latest?.at ?? null
    })
  }
  return groups
}

export function normalizeCustomGroups(raw: unknown): CustomGroupConfig[] {
  if (!Array.isArray(raw)) return []
  const result: CustomGroupConfig[] = []
  const seenIds = new Set<string>()

  for (const item of raw) {
    if (!item || typeof item !== 'object') continue
    const g = item as Record<string, unknown>
    const id = typeof g.id === 'string' && g.id.trim() ? g.id.trim() : ''
    const name = typeof g.name === 'string' && g.name.trim() ? g.name.trim() : ''
    if (!id || !name || seenIds.has(id)) continue
    seenIds.add(id)
    const icon = typeof g.icon === 'string' && g.icon.trim() ? g.icon.trim() : '👥'
    const botIds = Array.isArray(g.botIds)
      ? Array.from(new Set(g.botIds.filter((x): x is string => typeof x === 'string' && x.trim().length > 0)))
      : []
    result.push({ id, name, icon, botIds })
  }
  return result
}

function mapAgentStateToBotStatus(state: string | null | undefined): BotStatus | null {
  if (typeof state !== 'string' || !state) return null
  const s = state.toLowerCase()
  if (s === 'blocked' || s === 'waiting' || s === 'permission') return 'waiting'
  if (s === 'working' || s === 'running') return 'working'
  return null
}

const STATUS_PRIORITY: Record<BotStatus, number> = {
  waiting: 3,
  working: 2,
  idle: 1,
  paused: 0
}

export function inferBotStatus(
  bot: RawBotEntry,
  worktrees: readonly WorktreeRecord[],
  liveSignals: readonly LiveAgentSignal[],
  roster: readonly RawBotEntry[] = []
): { status: BotStatus; unread: boolean; lastActivityAt: number | null; activeSessionTitle: string | null } {
  let unread = false
  let lastActivityAt: number | null = null
  let inferred: BotStatus = bot.paused ? 'paused' : 'idle'
  let activeSessionTitle: string | null = null
  let sessionTitlePriority = -1

  const pickSessionTitle = (candidate: string | null | undefined, priority: number): void => {
    const trimmed = typeof candidate === 'string' ? candidate.trim() : ''
    if (!trimmed || trimmed === bot.name || trimmed === 'Home Chat') return
    if (priority >= sessionTitlePriority) {
      sessionTitlePriority = priority
      activeSessionTitle = trimmed
    }
  }

  const botWorktrees = worktrees.filter((w) => matchesBotWorktree(bot, w))

  const botWorktreeIds = new Set<string>()
  for (const wt of botWorktrees) {
    if (wt.worktreeId) botWorktreeIds.add(wt.worktreeId)
    if (wt.unread) unread = true
    if (typeof wt.lastActivityAt === 'number' && Number.isFinite(wt.lastActivityAt)) {
      if (lastActivityAt === null || wt.lastActivityAt > lastActivityAt) {
        lastActivityAt = wt.lastActivityAt
      }
    }
    if (!bot.paused && Array.isArray(wt.agents)) {
      for (const ag of wt.agents) {
        if (!ag || typeof ag !== 'object') continue
        const st = mapAgentStateToBotStatus(ag.state) ?? mapAgentStateToBotStatus(ag.mainAgent?.state)
        if (st && STATUS_PRIORITY[st] > STATUS_PRIORITY[inferred]) {
          inferred = st
        }
        if (st) {
          pickSessionTitle(ag.taskTitle ?? ag.activity?.title ?? ag.conversationName ?? ag.displayName, STATUS_PRIORITY[st])
        }
        if (typeof ag.updatedAt === 'number' && Number.isFinite(ag.updatedAt)) {
          if (lastActivityAt === null || ag.updatedAt > lastActivityAt) {
            lastActivityAt = ag.updatedAt
          }
        }
      }
    }
  }

  if (!bot.paused) {
    // A title alone cannot distinguish namesakes on different nodes.
    const uniqueName = !roster.some((b) => b.name === bot.name && (b.host !== bot.host || b.id !== bot.id))
    for (const sig of liveSignals) {
      const matchedByWorkspace = Boolean(sig.workspaceId && botWorktreeIds.has(sig.workspaceId))
      const matchedByTitle = uniqueName && sig.title?.includes(bot.name) &&
        !worktrees.some((w) => w.bot && w.worktreeId && w.worktreeId === sig.workspaceId)
      if (!matchedByWorkspace && !matchedByTitle) continue
      const st = mapAgentStateToBotStatus(sig.state)
      if (st && STATUS_PRIORITY[st] > STATUS_PRIORITY[inferred]) {
        inferred = st
      }
      if (st) {
        pickSessionTitle(sig.title, STATUS_PRIORITY[st])
      }
    }
  }

  return { status: inferred, unread, lastActivityAt, activeSessionTitle }
}

export function countStatuses(bots: readonly BotItem[]): StatusCounts {
  const counts: StatusCounts = {
    all: bots.length,
    waiting: 0,
    working: 0,
    idle: 0,
    paused: 0
  }
  for (const bot of bots) {
    counts[bot.status] += 1
  }
  return counts
}

export function sortBots(bots: BotItem[]): BotItem[] {
  return bots.sort((a, b) => {
    const pDiff = STATUS_PRIORITY[b.status] - STATUS_PRIORITY[a.status]
    if (pDiff !== 0) return pDiff
    if (a.isRemote !== b.isRemote) return a.isRemote ? 1 : -1
    return a.name.localeCompare(b.name, 'zh-CN')
  })
}

// Each roster item is shared by every group containing it. Deduplicate within
// this group only. Never let a stale UUID fall back to a different namesake.
function resolveGroupMembers(items: BotItem[], refs: GroupMemberRef[], id: string, name: string): BotItem[] {
  const members = new Set<BotItem>()
  for (const ref of refs) {
    let candidates = ref.remoteOnly ? items.filter((b) => b.isRemote) : items
    if (ref.host) {
      const exact = candidates.filter((b) => b.host === ref.host)
      candidates = exact.length || ref.host === 'local' ? exact :
        candidates.filter((b) => b.isRemote && b.hostLabel === ref.host)
    }
    const matches = candidates.filter((b) => b.id === ref.key)
    if (!matches.length && !ref.idOnly) {
      matches.push(...candidates.filter((b) => b.name === ref.key || `bot:${b.name}` === ref.key))
    }
    if (matches.length === 1) members.add(matches[0])
  }
  for (const bot of members) {
    bot.groupId ??= id
    bot.groupIds.push(id)
    bot.groupNames.push(name)
  }
  return sortBots([...members])
}

export function buildBotsSnapshot(params: {
  rawBots: readonly RawBotEntry[]
  localMetaById: ReadonlyMap<string, LocalBotMeta>
  localMetaByName: ReadonlyMap<string, LocalBotMeta>
  avatarAssets?: ReadonlyMap<string, string> | Record<string, string>
  worktrees: readonly WorktreeRecord[]
  liveSignals: readonly LiveAgentSignal[]
  dbGroups: readonly ParsedDbGroup[]
  customGroups: readonly CustomGroupConfig[]
  unreachableHosts?: readonly string[]
  warnings?: readonly string[]
  now?: number
}): BotsSnapshot {
  const { rawBots, localMetaById, localMetaByName, worktrees, liveSignals, dbGroups, customGroups } = params
  const unreachableSet = new Set(
    (params.unreachableHosts ?? []).map((h) => h.trim()).filter((h) => h.length > 0 && h !== 'local')
  )
  const usedAvatarAssets: Record<string, string> = {}
  const lookupAsset = (key: string): string | undefined => {
    if (!params.avatarAssets) return undefined
    if (params.avatarAssets instanceof Map) return params.avatarAssets.get(key)
    return (params.avatarAssets as Record<string, string>)[key]
  }

  const roster = new Map(rawBots.map((b) => [JSON.stringify([b.host, b.id]), b]))
  const items: BotItem[] = [...roster.values()].map((raw) => {
    const meta = raw.host === 'local' ? localMetaById.get(raw.id) ?? localMetaByName.get(raw.name) : undefined
    const avatar = meta?.avatar ?? null
    const agent = raw.agent !== 'unknown' ? raw.agent : meta?.agent ?? 'unknown'
    const { emoji, accentColor } = deriveBotVisual(raw.name, avatar, raw.specialty)
    const { status, unread, lastActivityAt, activeSessionTitle } = inferBotStatus(raw, worktrees, liveSignals, rawBots)
    const isRemote = raw.host !== 'local'
    const hostUnreachable = isRemote && unreachableSet.has(raw.host)
    // Current CLI worktree summaries identify bots by name, not by bot UUID.
    // A name must be unique on the requested host before it can identify a Home.
    const ambiguous = isRemote && rawBots.some((b) => b.id !== raw.id && b.host === raw.host && b.name === raw.name)
    const folderWorkspaceId = hostUnreachable || ambiguous ? null : findBotHomeFolderWorkspaceId(raw, worktrees)

    let avatarKey: string | null = null
    if (meta?.avatarDataUrl) {
      avatarKey = meta.avatarKey || `custom:${raw.id}`
      usedAvatarAssets[avatarKey] = meta.avatarDataUrl
    } else if (avatar) {
      const mascotId = parseMascotId(avatar)
      if (mascotId) {
        const key = `mascot:${mascotId}`
        const assetUrl = lookupAsset(key)
        if (assetUrl) {
          avatarKey = key
          usedAvatarAssets[key] = assetUrl
        }
      } else if (avatar.startsWith('data:image/')) {
        avatarKey = `custom:${raw.id}`
        usedAvatarAssets[avatarKey] = avatar
      }
    }

    const avatarColor = isHexColor(meta?.avatarColor)
      ? meta.avatarColor.trim()
      : parseMascotId(avatar)
        ? DEFAULT_MASCOT_BG_COLOR
        : null

    return {
      id: raw.id,
      name: raw.name,
      shortName: deriveShortName(raw.name),
      agent,
      // Inline images travel once in avatarAssets, never inside each membership.
      avatar: avatar?.startsWith('data:image/') ? null : avatar,
      avatarKey,
      avatarColor,
      emoji,
      accentColor,
      specialty: raw.specialty,
      paused: raw.paused,
      host: raw.host,
      hostLabel: isRemote ? raw.hostLabel : '本机',
      isRemote,
      chatsCount: raw.chatsCount,
      hasHomeChat: raw.hasHomeChat,
      status,
      unread,
      lastActivityAt,
      groupId: null,
      groupIds: [],
      groupNames: [],
      folderWorkspaceId,
      hostUnreachable,
      ...(activeSessionTitle ? { activeSessionTitle } : {})
    }
  })

  const groups: BotGroup[] = []

  // Custom sections are independent of one another and of Orca's shared rooms.
  for (const cg of customGroups) {
    // Older preferences use bare IDs. The manager qualifies an ID only if it
    // occurs on multiple nodes, using the same (host, id) key as the roster.
    const refs = cg.botIds.map((key) => {
      const scoped = roster.get(key)
      return scoped ? { key: scoped.id, host: scoped.host, idOnly: true } : { key }
    })
    const members = resolveGroupMembers(items, refs, cg.id, cg.name)
    groups.push({
      id: cg.id,
      name: cg.name,
      icon: cg.icon || '👥',
      source: 'custom',
      botIds: members.map((m) => m.id),
      bots: members,
      counts: countStatuses(members),
      canOpenGroupChat: false
    })
  }

  for (const dg of dbGroups) {
    const refs = dg.members ?? dg.memberKeys.map((key) => ({ key }))
    const members = resolveGroupMembers(items, refs, dg.id, dg.name)
    groups.push({
      id: dg.id,
      name: dg.name,
      icon: dg.icon || '👥',
      source: 'db',
      botIds: members.map((m) => m.id),
      bots: members,
      counts: countStatuses(members),
      groupId: dg.rawId,
      host: dg.host,
      folder: dg.folder,
      folderWorkspaceId: dg.folderWorkspaceId,
      memberSessions: dg.memberSessions,
      canOpenGroupChat: Boolean(dg.folderWorkspaceId),
      latestPreview: dg.latestPreview,
      latestAuthor: dg.latestAuthor,
      lastActivityAt: dg.lastActivityAt
    })
  }

  const soloBots = sortBots(items.filter((b) => !b.groupIds.length))

  // Host summary list
  const hostMap = new Map<string, HostNodeInfo>()
  for (const bot of items) {
    const existing = hostMap.get(bot.host)
    if (existing) {
      existing.count += 1
    } else {
      hostMap.set(bot.host, {
        id: bot.host,
        label: bot.hostLabel,
        count: 1,
        isRemote: bot.isRemote,
        ...(bot.hostUnreachable ? { unreachable: true } : {})
      })
    }
  }
  for (const hostName of unreachableSet) {
    const existing = hostMap.get(hostName)
    if (existing) {
      existing.unreachable = true
    } else {
      hostMap.set(hostName, {
        id: hostName,
        label: hostName,
        count: 0,
        isRemote: true,
        unreachable: true
      })
    }
  }
  const hosts = Array.from(hostMap.values()).sort((a, b) => {
    if (a.isRemote !== b.isRemote) return a.isRemote ? 1 : -1
    return a.label.localeCompare(b.label, 'zh-CN')
  })

  return {
    groups,
    soloBots,
    customGroups: customGroups.map((g) => ({ ...g, botIds: [...g.botIds] })),
    avatarAssets: usedAvatarAssets,
    hosts,
    unreachableHosts: Array.from(unreachableSet),
    counts: countStatuses(items),
    updatedAt: params.now ?? Date.now(),
    warnings: [...(params.warnings ?? [])]
  }
}

export function formatStatusBarSummary(counts: StatusCounts): {
  text: string
  tone: 'neutral' | 'success' | 'warning'
  tooltip: string
} {
  const tooltip = `Bot 指挥台：共 ${counts.all} 个 Bot（${counts.waiting} 等你处理，${counts.working} 工作中，${counts.idle} 空闲，${counts.paused} 已暂停）`
  if (counts.waiting > 0 && counts.working > 0) {
    return {
      text: `${counts.waiting} 等你 · ${counts.working} 运行`,
      tone: 'warning',
      tooltip
    }
  }
  if (counts.waiting > 0) {
    return {
      text: `${counts.waiting} 个 Bot 等你`,
      tone: 'warning',
      tooltip
    }
  }
  if (counts.working > 0) {
    return {
      text: `${counts.working} 个 Bot 工作中`,
      tone: 'success',
      tooltip
    }
  }
  return {
    text: `${counts.all} 个 Bot`,
    tone: 'neutral',
    tooltip
  }
}
