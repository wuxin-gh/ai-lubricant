// Pure panel state, filtering, and HTML rendering helpers.
// Shared by src/web/panel.js (browser frame) and src/web/panel.test.ts (Node unit tests).

import { botKey, membershipIndex } from './membership.mjs'

export const STATUS_LABELS = {
  working: '工作中',
  waiting: '等你处理',
  idle: '空闲',
  paused: '已暂停'
}

export const GROUP_MEMBER_PROXY_SESSION_PREFIX = 'bot-group-member-'

export function isGroupMemberProxySessionId(sessionId) {
  return typeof sessionId === 'string' && sessionId.trim().replace(/^chat:/, '').startsWith(GROUP_MEMBER_PROXY_SESSION_PREFIX)
}

export function escapeHtml(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}

export function createInitialPanelState() {
  return {
    view: 'grid',
    selectedBotId: null,
    selectedBotHost: null,
    selectedGroupId: null,
    collapsed: {},
    managerOpen: false,
    draftGroups: [],
    avatarCache: {},
    expandedChatsBot: null,
    expandedChats: [],
    expandedChatsLoading: false,
    expandedChatsError: '',
    loading: true,
    snapshot: null
  }
}

// ─────────────────────────────────────────────────────────────────────────────
// 「Bot 指挥台+」extensions: 项目卡 / 待审查 / 会话 数字 / 所有待审 弹层.
// Everything below only ADDS to the original renderers; the Bot 指挥台 look is untouched.
// ─────────────────────────────────────────────────────────────────────────────

const BOT_REVIEW_PREFIX = 'bot:'
const PROJECT_REVIEW_PREFIX = 'project:'
const PROJECT_SECTION_PREFIX = 'project-repo:'

export function emptyCardStats() {
  return { reviewCount: 0, sessionCount: 0 }
}

/** Read the worker's `plus.*` snapshot half without crashing an older/partial payload. */
export function plusState() {
  const snapshot = arguments.length ? arguments[0] : null
  const source = snapshot && typeof snapshot === 'object' ? snapshot : {}
  return {
    projectGroups: Array.isArray(source.projectGroups) ? source.projectGroups : [],
    reviewCards: Array.isArray(source.reviewCards) ? source.reviewCards : [],
    botStats: source.botStats && typeof source.botStats === 'object' ? source.botStats : {},
    projectStats: source.projectStats && typeof source.projectStats === 'object' ? source.projectStats : {},
    sessionsByOwner: source.sessionsByOwner && typeof source.sessionsByOwner === 'object' ? source.sessionsByOwner : {},
    ownerBySessionId: source.ownerBySessionId && typeof source.ownerBySessionId === 'object' ? source.ownerBySessionId : {},
    allReviewCount: typeof source.allReviewCount === 'number' ? source.allReviewCount : 0,
    counts: source.counts && typeof source.counts === 'object' ? source.counts : { review: 0, working: 0, done: 0 },
    error: typeof source.error === 'string' ? source.error : null
  }
}

export function statsForBotCard(plus, botName) {
  const s = plus?.botStats?.[botName]
  return s && typeof s === 'object' ? { reviewCount: Number(s.reviewCount) || 0, sessionCount: Number(s.sessionCount) || 0 } : emptyCardStats()
}

export function statsForProjectCard(plus, projectId) {
  const s = plus?.projectStats?.[projectId]
  return s && typeof s === 'object' ? { reviewCount: Number(s.reviewCount) || 0, sessionCount: Number(s.sessionCount) || 0 } : emptyCardStats()
}

/** A card is the pair (kind, id): `bot:<botName>`, `project:<worktreeId>` or `other:<workspace>`.
 *  `other` is used only by the「未关联」section's cards so their popups read the right owner bucket. */
export function cardOwnerKey(kind, id) {
  if (kind === 'project') return `${PROJECT_REVIEW_PREFIX}${id}`
  if (kind === 'other') return `other:${id}`
  return `${BOT_REVIEW_PREFIX}${id}`
}

/** Pending-review rows for one card (bucket === 'review'), newest first. */
export function reviewCardsForOwner(plus, kind, id) {
  const key = cardOwnerKey(kind, id)
  return (plus?.reviewCards || [])
    .filter((c) => c && c.bucket === 'review' && plus?.ownerBySessionId?.[c.id] === key)
    .sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0))
}

/** Session rows for one card (every live session the owner owns). */
export function sessionsForOwner(plus, kind, id) {
  const rows = plus?.sessionsByOwner?.[cardOwnerKey(kind, id)]
  return Array.isArray(rows) ? rows.slice().sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0)) : []
}

/** Every pending review across all Bots and projects, newest first (the「所有待审」popup). */
export function allReviewRows(plus, opts = {}) {
  const includeRead = opts.includeRead === true
  return (plus?.reviewCards || [])
    .filter((c) => c && (c.bucket === 'review' || (includeRead && c.bucket === 'read')))
    .sort((a, b) => {
      const ar = a.bucket === 'read' ? 1 : 0
      const br = b.bucket === 'read' ? 1 : 0
      if (ar !== br) return ar - br
      return (b.updatedAt || 0) - (a.updatedAt || 0)
    })
}

/** Count of 已阅 cards across all owners (for the filter chip). */
export function countReadCards(plus) {
  return (plus?.reviewCards || []).filter((c) => c && c.bucket === 'read').length
}

/** Human label for an owner key, used in the aggregate popup («需求编写 · 需求评审»). */
export function ownerLabel(plus, ownerKey, ownerNames) {
  if (!ownerKey) return ''
  if (ownerKey.startsWith(BOT_REVIEW_PREFIX)) return ownerKey.slice(BOT_REVIEW_PREFIX.length)
  if (ownerKey.startsWith(PROJECT_REVIEW_PREFIX)) {
    const id = ownerKey.slice(PROJECT_REVIEW_PREFIX.length)
    if (ownerNames?.[ownerKey]) return ownerNames[ownerKey]
    for (const group of plus?.projectGroups || []) {
      for (const item of group.items || []) {
        if (item.id === id) return `${item.repo} · ${item.name}`
      }
    }
    return id
  }
  return ownerKey.replace(/^other:/, '')
}

/** `project:<wt>` owners of every project card, so the aggregate popup can name them. */
export function projectOwnerNames(plus) {
  const out = {}
  for (const group of plus?.projectGroups || []) {
    for (const item of group.items || []) {
      out[cardOwnerKey('project', item.id)] = `${item.repo} · ${item.name}`
    }
  }
  return out
}

/** Fake Bot item for a project card so the SAME avatar / status / card markup can be reused. */
export function projectAsBotItem(item, plus) {
  const stats = statsForProjectCard(plus, item.id)
  const rows = sessionsForOwner(plus, 'project', item.id)
  const working = rows.some((r) => r.rawState === 'working')
  const waiting = stats.reviewCount > 0
  return {
    id: item.id,
    name: item.name,
    shortName: item.name,
    agent: 'project',
    avatar: null,
    avatarKey: null,
    avatarColor: 'rgba(99, 102, 241, 0.22)',
    avatarUrl: null,
    emoji: '📁',
    accentColor: 'rgba(99, 102, 241, 0.22)',
    // The card shows the workspace name (e.g. bot-center-plus) and its 会话/待审 counts — not the
    // branch (owner asked to mirror the built-in chat plugin, which lists conversations).
    specialty: item.branch || item.repo,
    branch: item.branch || null,
    paused: false,
    host: item.isRemote ? item.hostLabel : 'local',
    hostLabel: item.hostLabel,
    isRemote: Boolean(item.isRemote),
    chatsCount: rows.length,
    hasHomeChat: false,
    status: waiting ? 'waiting' : working ? 'working' : 'idle',
    unread: false,
    lastActivityAt: null,
    groupId: null,
    groupIds: [],
    groupNames: [],
    folderWorkspaceId: item.workspaceId || null,
    isProject: true,
    projectRepo: item.repo
  }
}

/**
 * Two clickable numbers on a card's status line (待审查 / 会话). Rendered as small pills styled
 * like the original `.chat-count-btn` so the narrow sidebar keeps its compact single-line look.
 */
export function renderCardNumbersHtml(kind, id, stats) {
  const review = Number(stats?.reviewCount) || 0
  const sessions = Number(stats?.sessionCount) || 0
  const reviewCls = review > 0 ? 'review-count-btn has-items' : 'review-count-btn is-empty'
  // Icon + number keeps a 3-column narrow grid from feeling cramped; the word lives in the tooltip
  // and an aria-label so screen readers still hear it.
  return (
    `<button type="button" class="${reviewCls}" data-review-card="${escapeHtml(id)}" data-card-kind="${kind}" title="待审查 ${review} 条：查看该卡片待审查的对话" aria-label="待审查 ${review} 条"><span class="snum-ic">◔</span>${review}</button>` +
    `<button type="button" class="session-count-btn" data-sessions-card="${escapeHtml(id)}" data-card-kind="${kind}" title="会话 ${sessions} 个：查看该卡片的全部会话" aria-label="会话 ${sessions} 个"><span class="snum-ic">▤</span>${sessions}</button>`
  )
}

/** The independent「跳转」icon button: the ONLY way a card body opens its workspace now. */
export function renderJumpButtonHtml(kind, id) {
  const label = kind === 'project' ? '打开项目工作区' : '打开该 Bot 主工作区'
  return `<button type="button" class="jump-btn" data-jump-card="${escapeHtml(id)}" data-card-kind="${kind}" title="${escapeHtml(label)}" aria-label="${escapeHtml(label)}">↗</button>`
}

/**
 * A card's status line: `botStatusLabel` text on the left, the two clickable numbers on the right.
 * `flex` + `min-width:0` + truncation keeps this on ONE line without overflowing a narrow sidebar.
 */
function renderCardStatusRowHtml(bot, kind, id, stats) {
  // The 空闲/工作中/等你处理 label is dropped (owner asked for it gone); the running/idle signal
  // still reads from the status dot on the avatar plus the two counts.
  return (
    `<div class="card-meta card-status-row">` +
    `<span class="card-status-actions">${renderCardNumbersHtml(kind, id, stats)}</span>` +
    `</div>`
  )
}

/** Project cards live in their own「项目」sections, one per git repo, drawn exactly like Bot cards. */
export function getProjectSections(plus) {
  const sections = []
  for (const group of plus?.projectGroups || []) {
    const bots = (group.items || []).map((item) => projectAsBotItem(item, plus))
    if (!bots.length) continue
    sections.push({
      id: `${PROJECT_SECTION_PREFIX}${group.repo}`,
      name: group.name || group.repo,
      icon: '📁',
      kind: 'project',
      bots,
      members: bots,
      waitingCount: bots.filter((b) => b.status === 'waiting').length,
      workingCount: bots.filter((b) => b.status === 'working').length
    })
  }
  return sections
}

/**
 * Card identity + display name for one unclaimed owner key.
 * `project:<worktreeId>` is an orphan worktree with no project card, so the jump must carry the
 * real worktree id (`kind: 'project'` → `workspace.open`, same as a project card).
 */
function unlinkedOwnerMeta(ownerKey, sessions) {
  const key = String(ownerKey || '')
  const sample = (sessions || []).find(Boolean) || {}
  if (key.startsWith('project:')) {
    const id = key.slice('project:'.length)
    const name = (sample.workspace || '').trim() || id
    return { ownerKind: 'project', ownerId: id, name, emoji: '📁', jumpId: id }
  }
  if (key.startsWith('bot:')) {
    const name = key.slice('bot:'.length)
    return { ownerKind: 'bot', ownerId: name, name, emoji: '🤖', jumpId: name }
  }
  const name = key.replace(/^other:/, '') || (sample.workspace || '').trim() || '未分组'
  // No worktree id: this owner cannot be opened through `workspace.open`; the card stays visible
  // (sessions/reviews still reachable) and the 跳转 button explains why it cannot jump.
  return { ownerKind: 'other', ownerId: name, name, emoji: '🔗', jumpId: '' }
}

/**
 * Unclaimed sessions: owners in `sessionsByOwner` that are neither a Bot card nor a Project card.
 * They are folded into ONE「未关联」section (one card per distinct owner) with the same card shape
 * as a Bot card so the panel never silently drops a live session.
 */
export function getUnlinkedSection(plus, snapshot) {
  if (!plus) return null
  const botNames = new Set(getAllBotsFromSnapshot(snapshot).map((b) => b.name))
  const projectIds = new Set()
  for (const group of plus.projectGroups || []) {
    for (const item of group.items || []) if (item?.id) projectIds.add(item.id)
  }

  const cards = []
  for (const [ownerKey, rows] of Object.entries(plus.sessionsByOwner || {})) {
    if (!Array.isArray(rows) || rows.length === 0) continue
    let covered = false
    if (ownerKey.startsWith('bot:')) covered = botNames.has(ownerKey.slice('bot:'.length))
    else if (ownerKey.startsWith('project:')) covered = projectIds.has(ownerKey.slice('project:'.length))
    if (covered) continue

    const meta = unlinkedOwnerMeta(ownerKey, rows)
    const sorted = rows.slice().sort((a, b) => (b.updatedAt || 0) - (a.updatedAt || 0))
    const working = sorted.some((r) => r.rawState === 'working')
    const reviewCount = sorted.filter((r) => r.bucket === 'review').length
    const waiting = sorted.some((r) => r.bucket === 'review' || r.rawState === 'blocked' || r.needsDecision === true)
    cards.push({
      id: meta.ownerId,
      name: meta.name,
      shortName: meta.name,
      agent: meta.ownerKind,
      avatar: null,
      avatarKey: null,
      avatarColor: 'rgba(139, 92, 246, 0.22)',
      avatarUrl: null,
      emoji: meta.emoji,
      accentColor: 'rgba(139, 92, 246, 0.22)',
      specialty: '未关联',
      paused: false,
      host: 'local',
      hostLabel: '本机',
      isRemote: false,
      chatsCount: sorted.length,
      hasHomeChat: false,
      status: waiting ? 'waiting' : working ? 'working' : 'idle',
      unread: false,
      lastActivityAt: null,
      groupId: null,
      groupIds: [],
      groupNames: [],
      folderWorkspaceId: null,
      // An unclaimed worktree is drawn like a project card (jump = open its workspace) but is NOT
      // `isProject`, so its popups keep reading the `project:<id>` owner bucket it belongs to.
      isProject: false,
      noJump: !meta.jumpId,
      isUnlinked: true,
      ownerKind: meta.ownerKind,
      ownerId: meta.ownerId,
      jumpId: meta.jumpId,
      reviewCount,
      sessionCount: sorted.length
    })
  }

  if (!cards.length) return null
  cards.sort((a, b) => a.name.localeCompare(b.name, 'zh-Hans-CN'))
  return {
    id: 'unlinked-owners',
    name: '未关联',
    icon: '🔗',
    kind: 'unlinked',
    bots: cards,
    members: cards,
    waitingCount: cards.filter((c) => c.status === 'waiting').length,
    workingCount: cards.filter((c) => c.status === 'working').length
  }
}

/** Pending-review count for one unlinked card, read from its owner's session rows. */
export function unlinkedCardStats(plus, ownerKey) {
  const rows = plus?.sessionsByOwner?.[ownerKey]
  if (!Array.isArray(rows)) return emptyCardStats()
  return {
    reviewCount: rows.filter((r) => r.bucket === 'review').length,
    sessionCount: rows.length
  }
}

/** Resolve the owner key a card's "跳转" button jumps to, for an unlinked card. */
export function unlinkedOwnerKey(kind, id) {
  if (kind === 'project') return `project:${id}`
  if (kind === 'bot') return `bot:${id}`
  return `other:${id}`
}

/** Sum the pending-review (review-bucket) counts of every Bot in a group section. */
export function groupReviewCount(section, plus) {
  let total = 0
  for (const bot of section.members || section.bots || []) {
    const stats = plus?.botStats?.[bot.name]
    if (stats && typeof stats.reviewCount === 'number') total += stats.reviewCount
  }
  return total
}

export function botOpenError(bot, chatId) {
  if (!bot) return '未找到对应的 Bot，请刷新列表后重试。'
  if (isGroupMemberProxySessionId(chatId)) {
    return '已拦截打开成员 Bot 的内部群组代理会话，请直接点击群组「进群聊」进入。'
  }
  if (!bot.isRemote && (!bot.host || bot.host === 'local')) return ''
  if (!bot.host || bot.host === 'local') return '缺少远端节点信息，请刷新 Bot 列表后重试。'
  const node = bot.hostLabel || bot.host
  if (bot.hostUnreachable) return `远端节点 ${node} 离线或不可达，请检查连接后刷新。`
  return ''
}

function botOpenHint(bot) {
  return botOpenError(bot) || (bot.isRemote && !bot.folderWorkspaceId
    ? `节点 ${bot.hostLabel || bot.host} 上的「${bot.name}」缺少主工作区 ID，点击向此节点重新核实。` : '')
}

export function buildOpenChatPayload(bot, chatId) {
  const trimmedChatId = typeof chatId === 'string' && chatId.trim() ? chatId.trim() : ''
  const payload = {
    targetType: trimmedChatId ? 'chat' : 'bot',
    botName: typeof bot?.name === 'string' ? bot.name : ''
  }
  if (typeof bot?.id === 'string' && bot.id.trim()) {
    payload.botId = bot.id.trim()
  }
  if (typeof bot?.host === 'string' && bot.host.trim()) {
    payload.host = bot.host.trim()
  }
  if (trimmedChatId) {
    payload.chatId = trimmedChatId
  } else if (payload.host && payload.host !== 'local' && typeof bot.folderWorkspaceId === 'string' && bot.folderWorkspaceId.trim()) {
    payload.folderWorkspaceId = bot.folderWorkspaceId.trim()
  }
  return payload
}

export function buildListChatsPayload(bot, includeAll = false) {
  const payload = {
    botName: typeof bot?.name === 'string' ? bot.name : ''
  }
  if (typeof bot?.host === 'string' && bot.host.trim()) {
    payload.host = bot.host.trim()
  }
  if (includeAll) {
    payload.includeAll = true
  }
  return payload
}

export function buildOpenGroupChatPayload(group) {
  const payload = {
    targetType: 'group',
    groupId: typeof group?.id === 'string' ? group.id : ''
  }
  if (typeof group?.name === 'string' && group.name.trim()) {
    payload.groupName = group.name.trim()
  }
  if (typeof group?.host === 'string' && group.host.trim()) {
    payload.host = group.host.trim()
  }
  if (typeof group?.folderWorkspaceId === 'string' && group.folderWorkspaceId.trim()) {
    payload.folderWorkspaceId = group.folderWorkspaceId.trim()
  }
  return payload
}

export function resolveBotAvatarUrl(bot, snapshot, avatarCache) {
  if (!bot) return null
  if (typeof bot.avatarUrl === 'string' && bot.avatarUrl.startsWith('data:image/')) {
    return bot.avatarUrl
  }
  const key = bot.avatarKey
  if (!key) return null
  const fromSnap = snapshot?.avatarAssets?.[key]
  if (typeof fromSnap === 'string' && fromSnap.startsWith('data:image/')) {
    return fromSnap
  }
  const fromCache = avatarCache?.[key]
  if (typeof fromCache === 'string' && fromCache.startsWith('data:image/')) {
    return fromCache
  }
  return null
}

export function renderAvatarInnerHtml(bot, snapshot, avatarCache, mini = false) {
  const url = resolveBotAvatarUrl(bot, snapshot, avatarCache)
  if (url) {
    const cls = mini ? 'mini-avatar-img' : 'avatar-img'
    return `<img class="${cls}" src="${escapeHtml(url)}" alt="${escapeHtml(bot.name || '')}" />`
  }
  return escapeHtml(bot?.emoji || '🤖')
}

export function getVisibleSections(snapshot, state) {
  if (!snapshot) return []
  const sections = []

  const { groups, soloBots } = membershipIndex(snapshot)
  for (const group of groups) {
    if (!group.bots.length && group.source === 'custom') continue
    sections.push({
      id: group.id,
      groupId: group.groupId || null,
      name: group.name,
      icon: group.icon || '👥',
      kind: 'group',
      source: group.source || 'custom',
      host: group.host || 'local',
      folder: group.folder || null,
      folderWorkspaceId: group.folderWorkspaceId || null,
      canOpenGroupChat: Boolean(group.canOpenGroupChat),
      latestPreview: group.latestPreview || null,
      latestAuthor: group.latestAuthor || null,
      lastActivityAt: group.lastActivityAt ?? null,
      bots: group.bots,
      members: group.bots,
      waitingCount: group.bots.filter((b) => b.status === 'waiting').length,
      workingCount: group.bots.filter((b) => b.status === 'working').length
    })
  }

  if (soloBots.length > 0) {
    sections.push({
      id: 'solo-bots',
      name: '独立 Bot',
      icon: '🤖',
      kind: 'solo',
      bots: soloBots,
      waitingCount: soloBots.filter((b) => b.status === 'waiting').length,
      workingCount: soloBots.filter((b) => b.status === 'working').length
    })
  }

  // Project cards: one「项目」section per git repo, drawn with the same card markup.
  for (const projSection of getProjectSections(state.plus)) {
    sections.push(projSection)
  }

  // Unclaimed sessions folded into ONE「未关联」section (after projects, before nothing else).
  const unlinked = getUnlinkedSection(state.plus, snapshot)
  if (unlinked) sections.push(unlinked)

  return sections
}

export function getAllBotsFromSnapshot(snapshot) {
  return membershipIndex(snapshot).bots
}

export function findPanelBot(snapshot, id, host) {
  const entry = membershipIndex(snapshot).byKey.get(botKey({ id, host }))
  return entry && !entry.ambiguous && entry.bot.id === id && entry.bot.host === host ? entry.bot : null
}

export function selectPanelWorkspace(state, workspaceId) {
  const id = (workspaceId || '').replace(/^folder:/, '')
  const { groups, bots } = membershipIndex(state.snapshot)
  const matches = (item) => id && item.folderWorkspaceId?.replace(/^folder:/, '') === id
  const group = groups.find((g) => g.source === 'db' && matches(g))
  // A paired workspace may have no local context. Keep its confirmed receipt.
  const bot = id ? bots.find(matches) : bots.find((b) => b.isRemote && !b.hostUnreachable &&
    b.host === state.selectedBotHost && b.id === state.selectedBotId)
  state.selectedGroupId = group?.id ?? null
  state.selectedBotId = group ? null : bot?.id ?? null
  state.selectedBotHost = group ? null : bot?.host ?? null
}

export function toggleDraftMembership(groups, groupId, botId) {
  const group = groups.find((g) => g.id === groupId)
  if (!group || !botId) return
  group.botIds = group.botIds.includes(botId)
    ? group.botIds.filter((id) => id !== botId)
    : [...group.botIds, botId]
}

function renderMemberships(bot, state) {
  if (!bot.groupNames?.length) return ''
  const label = escapeHtml(bot.groupNames.join('、'))
  return `<div class="bot-memberships" title="${label}">${label}</div>`
}

function botStatusLabel(bot) {
  if (bot.hostUnreachable) return '节点离线'
  if (bot.isRemote && !bot.folderWorkspaceId) return '待同步'
  return STATUS_LABELS[bot.status] || bot.status
}

export function shortHostBadge(hostLabel) {
  if (!hostLabel) return '远端'
  if (/^\d+\.\d+\.\d+\.\d+$/.test(hostLabel)) {
    const parts = hostLabel.split('.')
    return `.${parts[3]}`
  }
  return hostLabel.length > 6 ? hostLabel.slice(0, 6) : hostLabel
}

function renderGroupStackedAvatarsHtml(section, state) {
  const previewBots = (section.members || section.bots || []).slice(0, 2)
  if (previewBots.length === 0) {
    return `<span class="group-icon">${escapeHtml(section.icon || '👥')}</span>`
  }
  let html = '<div class="group-stack-av">'
  for (const bot of previewBots) {
    const avatarBg = bot.avatarColor || bot.accentColor
    const avatarInner = renderAvatarInnerHtml(bot, state.snapshot, state.avatarCache, false)
    html += `<div class="mini-av" style="background:${escapeHtml(avatarBg)}">${avatarInner}</div>`
  }
  html += '</div>'
  return html
}

function buildGroupSummaryText(section) {
  if (section.latestPreview) {
    const prefix = section.latestAuthor ? `${section.latestAuthor}：` : ''
    return `${prefix}${section.latestPreview}`
  }
  const parts = []
  if (section.waitingCount > 0) parts.push(`${section.waitingCount} 等你`)
  if (section.workingCount > 0) parts.push(`${section.workingCount} 运行`)
  if (parts.length > 0) return parts.join(' · ')
  const names = (section.members || section.bots || []).map((b) => b.name).join('、')
  return names ? `成员：${names}` : '点击进入群聊'
}

export function renderSectionsHtml(sections, state) {
  if (state.loading && !state.snapshot) {
    return '<div class="empty-state">正在加载 Bot 列表…</div>'
  }
  if (!sections.length) {
    if (!state.snapshot || state.snapshot.rosterError) {
      const message = state.snapshot?.rosterError?.message || '读取 Bot 列表失败，请稍后刷新。'
      return `<div class="empty-state">${escapeHtml(message)}</div>`
    }
    if (state.snapshot.counts?.all === 0) {
      return state.snapshot.unreachableHosts?.length
        ? '<div class="empty-state">有节点离线或不可达，请检查连接后刷新。</div>'
        : '<div class="empty-state">暂无 Bot。请在 Orca 中创建 Bot 后刷新。</div>'
    }
    return '<div class="empty-state">没有匹配的 Bot</div>'
  }

  let html = ''
  for (const section of sections) {
    const isCollapsed = Boolean(state.collapsed[section.id])
    const total = section.members?.length ?? section.bots.length
    html += `<div class="group-block ${isCollapsed ? 'collapsed' : ''}" data-group="${escapeHtml(section.id)}">`

    if (section.kind === 'unlinked') {
      // Same Bot-group header style, but the stacked avatars are replaced by the section icon and
      // there is no「进群聊」tag (a 未关联 owner has no group chat to enter).
      const caretChar = isCollapsed ? '▸' : '▾'
      const summaryText = buildGroupSummaryText(section)
      html += `<div class="group-header-a" data-toggle-group="${escapeHtml(section.id)}" title="点击折叠 / 展开这个群">`
      if (section.bots.length) html += `<button type="button" class="group-collapse-btn" data-toggle-group="${escapeHtml(section.id)}" aria-expanded="${isCollapsed ? 'false' : 'true'}" title="折叠 / 展开群成员">${caretChar}</button>`
      html += `<div class="group-open-area">`
      html += `<div class="group-open-left">`
      html += `<span class="group-icon">${escapeHtml(section.icon || '🔗')}</span>`
      html += `<div class="group-text-col">`
      html += `<div class="group-name-line">`
      html += `<span class="group-name">${escapeHtml(section.name)}</span>`
      html += `<span class="group-count">${total}</span>`
      const reviewCount = section.bots.reduce((n, b) => n + (Number(b.reviewCount) || 0), 0)
      if (reviewCount > 0) {
        html += `<span class="group-review-tag" title="该群组下有 ${reviewCount} 条对话待审查">审查 ${reviewCount}</span>`
      }
      if (section.waitingCount > 0) {
        html += `<span class="mini-badge waiting"><span class="dot waiting"></span>${section.waitingCount} 等你</span>`
      }
      if (section.workingCount > 0) {
        html += `<span class="mini-badge working"><span class="dot working"></span>${section.workingCount} 运行</span>`
      }
      html += `</div>`
      html += `<div class="group-preview" title="${escapeHtml(summaryText)}">${escapeHtml(summaryText)}</div>`
      html += `</div></div>`
      html += `</div>`
    } else if (section.kind === 'group' && (section.source === 'db' || section.canOpenGroupChat)) {
      const groupSelected = state.selectedGroupId === section.id ? 'selected' : ''
      const summaryText = buildGroupSummaryText(section)
      const openTitle = section.canOpenGroupChat
        ? escapeHtml(`进入「${section.name}」群聊，可在「群组设置」中添加 Bot`)
        : escapeHtml(`「${section.name}」暂未关联本机群聊工作区，请从左侧边栏打开`)
      const actionTagHtml = section.canOpenGroupChat
        ? `<button type="button" class="enter-chat-tag" data-open-group="${escapeHtml(section.id)}" data-target-type="group" title="${openTitle}">进群聊 ↗</button>`
        : '<span class="enter-chat-tag sidebar-hint-tag" title="左侧边栏打开">左侧栏打开</span>'
      const caretChar = isCollapsed ? '▸' : '▾'
      // Only the「进群聊 ↗」tag opens the chat; every other spot on the header collapses the group.
      html += `<div class="group-header-a ${groupSelected}" data-toggle-group="${escapeHtml(section.id)}" title="点击折叠 / 展开这个群">`
      if (section.bots.length) html += `<button type="button" class="group-collapse-btn" data-toggle-group="${escapeHtml(section.id)}" aria-expanded="${isCollapsed ? 'false' : 'true'}" title="折叠 / 展开群成员">${caretChar}</button>`
      html += `<div class="group-open-area">`
      html += `<div class="group-open-left">`
      html += renderGroupStackedAvatarsHtml(section, state)
      html += `<div class="group-text-col">`
      html += `<div class="group-name-line">`
      html += `<span class="group-name">${escapeHtml(section.name)}</span>`
      html += `<span class="group-count">${total}</span>`
      const reviewCount = groupReviewCount(section, state.plus)
      if (reviewCount > 0) {
        html += `<span class="group-review-tag" title="该群组下有 ${reviewCount} 条对话待审查">审查 ${reviewCount}</span>`
      }
      if (section.waitingCount > 0) {
        html += `<span class="mini-badge waiting"><span class="dot waiting"></span>${section.waitingCount} 等你</span>`
      }
      if (section.workingCount > 0) {
        html += `<span class="mini-badge working"><span class="dot working"></span>${section.workingCount} 运行</span>`
      }
      html += `</div>`
      html += `<div class="group-preview" title="${escapeHtml(summaryText)}">${escapeHtml(summaryText)}</div>`
      html += `</div></div>`
      html += actionTagHtml
      // Close `.group-header-a` AND `.group-block`: without the second close the next group
      // nests inside this one, pushing cards to the right and hiding groups when collapsed.
      html += `</div>`
      html += `</div>`
    } else {
      html += `<div class="group-header" data-toggle-group="${escapeHtml(section.id)}">`
      html += `<div class="group-left">`
      html += `<span class="chev">▾</span>`
      html += `<span class="group-icon">${escapeHtml(section.icon)}</span>`
      html += `<span class="group-name">${escapeHtml(section.name)}</span>`
      html += `<span class="group-count">${total}</span>`
      const reviewCount = groupReviewCount(section, state.plus)
      if (reviewCount > 0) {
        html += `<span class="group-review-tag" title="该分组下有 ${reviewCount} 条对话待审查">审查 ${reviewCount}</span>`
      }
      html += `</div>`
      html += `<div class="group-badges">`
      if (section.waitingCount > 0) {
        html += `<span class="mini-badge waiting"><span class="dot waiting"></span>${section.waitingCount} 等你</span>`
      }
      if (section.workingCount > 0) {
        html += `<span class="mini-badge working"><span class="dot working"></span>${section.workingCount} 运行</span>`
      }
      html += `</div></div>`
    }

    if (!section.bots.length) {
      html += '</div>'
      continue
    }
    html += `<div class="bot-container bot-grid">`
    for (const bot of section.bots) {
      const isUnlinked = bot.isUnlinked === true
      const isProject = bot.isProject === true
      const cardKind = isUnlinked ? bot.ownerKind : isProject ? 'project' : 'bot'
      const cardId = isUnlinked ? bot.ownerId : isProject ? bot.id : bot.name
      const stats = isUnlinked
        ? { reviewCount: Number(bot.reviewCount) || 0, sessionCount: Number(bot.sessionCount) || 0 }
        : isProject ? statsForProjectCard(state.plus, bot.id) : statsForBotCard(state.plus, bot.name)
      const sel = !isUnlinked && bot.id === state.selectedBotId && bot.host === state.selectedBotHost ? 'selected' : ''
      const paused = bot.status === 'paused' ? 'paused-card' : ''
      const projectCls = isProject ? 'project-card' : ''
      const titleAttr = escapeHtml(botOpenHint(bot) || `${bot.name}${bot.specialty ? '：' + bot.specialty : ''}`)
      html += `<div class="bot-card ${sel} ${paused} ${projectCls}" data-open-bot="${escapeHtml(bot.id)}" data-target-type="${cardKind}" data-card-kind="${cardKind}" data-bot-host="${escapeHtml(bot.host)}" title="${titleAttr}">`
      if (bot.isRemote) {
        html += `<span class="remote-tag" title="远端节点：${escapeHtml(bot.hostLabel)}">${escapeHtml(shortHostBadge(bot.hostLabel))}</span>`
      }
      // The ONLY jump affordance. The card body no longer opens anything. An unlinked owner
      // without a worktree id (「未关联」) has nowhere to jump, so its button explains why.
      if (isUnlinked && bot.noJump) {
        html += `<button type="button" class="jump-btn is-disabled" data-no-jump="1" title="无法定位该会话的工作区，请从左侧边栏打开" aria-label="无法定位工作区">↗</button>`
      } else {
        html += renderJumpButtonHtml(cardKind, cardId)
      }
      const avatarBg = bot.avatarColor || bot.accentColor
      const avatarInner = renderAvatarInnerHtml(bot, state.snapshot, state.avatarCache, false)
      html += `<div class="avatar-wrap">`
      html += `<div class="avatar-box" style="background:${escapeHtml(avatarBg)}">${avatarInner}</div>`
      html += `<span class="status-badge-dot ${escapeHtml(bot.status)}"></span>`
      html += `</div>`
      html += `<div class="card-name"><span>${escapeHtml(bot.name)}</span></div>`
      if (isProject || isUnlinked) {
        // Project cards mirror the built-in chat list: the newest conversation title, not the branch.
        const ownerRows = isProject
          ? sessionsForOwner(state.plus, 'project', bot.id)
          : sessionsForOwner(state.plus, bot.ownerKind, bot.ownerId)
        const latest = ownerRows[0]
        const sub = latest?.title || '暂无会话'
        html += `<div class="card-sub-line" title="${escapeHtml(sub)}">${escapeHtml(sub)}</div>`
      }
      html += renderCardStatusRowHtml(bot, cardKind, cardId, stats)
      html += `</div>`
    }
    html += `</div>`
    html += `</div>`
  }
  return html
}

export function renderStatusPillsHtml(counts, activeStatus) {
  const c = counts || { all: '—', waiting: '—', working: '—', idle: '—', paused: '—' }
  const defs = [
    { key: 'all', label: `全部 ${c.all}`, dot: '' },
    { key: 'waiting', label: `等你 ${c.waiting}`, dot: 'waiting' },
    { key: 'working', label: `工作中 ${c.working}`, dot: 'working' },
    { key: 'idle', label: `空闲 ${c.idle}`, dot: 'idle' },
    { key: 'paused', label: `暂停 ${c.paused}`, dot: 'paused' }
  ]
  return defs
    .map((d) => {
      const active = activeStatus === d.key ? 'active' : ''
      const dotHtml = d.dot ? `<span class="dot ${d.dot}"></span>` : ''
      return `<button type="button" class="pill ${active}" data-status="${d.key}">${dotHtml}${escapeHtml(d.label)}</button>`
    })
    .join('')
}

export function renderHostOptionsHtml(hosts, activeHost) {
  const options = [`<option value="all"${activeHost === 'all' ? ' selected' : ''}>全部节点</option>`]
  for (const h of hosts || []) {
    const selected = activeHost === h.id ? ' selected' : ''
    options.push(
      `<option value="${escapeHtml(h.id)}"${selected}>${escapeHtml(h.label)} (${h.count})${h.unreachable ? ' · 离线' : ''}</option>`
    )
  }
  return options.join('')
}

export function renderChatsDrawerHtml(state) {
  if (!state.expandedChatsBot) return ''
  const bot = state.expandedChatsBot
  const headAvatar = renderAvatarInnerHtml(bot, state.snapshot, state.avatarCache, true)
  let html = `<div class="chats-drawer-head">`
  html += `<span>${headAvatar} ${escapeHtml(bot.name)} · 会话列表</span>`
  html += `<button type="button" class="danger-btn" data-close-chats="1">关闭</button>`
  html += `</div>`

  if (state.expandedChatsLoading) {
    html += `<div class="empty-state" style="padding:12px;">正在拉取会话…</div>`
    return html
  }
  if (state.expandedChatsError) {
    html += `<div class="empty-state" style="padding:12px;">${escapeHtml(state.expandedChatsError)}</div>`
    return html
  }
  const visibleChats = (state.expandedChats || []).filter((chat) => chat && !isGroupMemberProxySessionId(chat.id))
  if (!visibleChats.length) {
    html += `<div class="empty-state" style="padding:12px;">暂无可用会话</div>`
    return html
  }

  for (const chat of visibleChats) {
    const preview = chat.lastSaid || chat.lastAsked || ''
    html += `<div class="chat-item" data-open-chat-id="${escapeHtml(chat.id)}" data-target-type="chat">`
    html += `<div class="chat-item-top">`
    html += `<span class="chat-item-title">${escapeHtml(chat.title)}</span>`
    if (chat.home) html += `<span class="chat-home-tag">Home</span>`
    html += `</div>`
    if (preview) {
      html += `<div class="chat-item-preview">${escapeHtml(preview.slice(0, 72))}</div>`
    }
    html += `</div>`
  }
  return html
}

export function renderManagerHtml(draftGroups, allBots, snapshot, avatarCache) {
  const dbGroups = membershipIndex(snapshot).groups.filter((g) => g.source === 'db')
  let html = ''

  if (dbGroups.length > 0) {
    html += `<div class="manager-section-label">Orca 已有群组（自动同步）</div>`
    html += '<div class="manager-hint">进群聊后，在 Orca「群组设置」中添加 Bot，再点刷新核对成员。</div>'
    for (const g of dbGroups) {
      const names = (g.bots || []).map((b) => b.name).join('、') || '暂无成员'
      const action = g.canOpenGroupChat && g.folderWorkspaceId
        ? `<button type="button" class="enter-chat-tag" data-open-group="${escapeHtml(g.id)}" data-target-type="group" aria-label="进入「${escapeHtml(g.name)}」群聊" title="进入「${escapeHtml(g.name)}」后打开群组设置">进群聊 ↗</button>`
        : '<span class="manager-source-tag">左侧栏打开</span>'
      html += `<div class="manager-readonly-card">`
      html += `<div class="manager-readonly-head"><span>${escapeHtml(g.icon || '👥')} ${escapeHtml(g.name)}</span>${action}</div>`
      html += `<div class="manager-readonly-members">成员（${g.bots.length}）：${escapeHtml(names)}</div>`
      html += `</div>`
    }
  }

  html += '<div class="manager-section-label">自定义分组</div>'
  html += '<div class="manager-hint">可把同一 Bot 放进多个分组。分组仅用于整理指挥台，Orca 群聊成员保持不变。</div>'

  if (!draftGroups.length) {
    html += '<div class="empty-state" style="padding:12px;">还没有自定义分组，可在上方新建并分配 Bot。</div>'
    return html
  }

  for (const group of draftGroups) {
    html += `<div class="manager-card" data-mgr-group="${escapeHtml(group.id)}">`
    html += `<div class="manager-card-top">`
    html += `<input class="manager-icon-input" data-mgr-icon="${escapeHtml(group.id)}" value="${escapeHtml(group.icon)}" maxlength="4" />`
    html += `<input class="manager-name-input" data-mgr-name="${escapeHtml(group.id)}" value="${escapeHtml(group.name)}" placeholder="群组名称" />`
    html += `<button type="button" class="danger-btn" data-mgr-delete="${escapeHtml(group.id)}">删除</button>`
    html += `</div>`
    html += `<div class="member-chips">`
    for (const bot of allBots) {
      const scoped = JSON.stringify([bot.host, bot.id])
      const collision = allBots.some((b) => b.id === bot.id && b.host !== bot.host)
      const key = collision || group.botIds.includes(scoped) ? scoped : bot.id
      const assigned = group.botIds.includes(key)
      const label = collision ? `${bot.name} · ${bot.hostLabel || bot.host}` : bot.name
      const chipAvatar = renderAvatarInnerHtml(bot, snapshot, avatarCache, true)
      html += `<button type="button" class="member-chip ${assigned ? 'assigned' : ''}" data-mgr-toggle-bot="${escapeHtml(key)}" aria-pressed="${assigned}">${chipAvatar}${escapeHtml(label)}</button>`
    }
    html += `</div>`
    html += `</div>`
  }
  return html
}

// ─────────────────────────────────────────────────────────────────────────────
// 「Bot 指挥台+」popups: 待审查 / 会话 / 所有待审. Same CSS vocabulary as the original panel
// (.chat-item, .chat-item-title, .chat-item-preview, .enter-chat-tag, .danger-btn, .primary-btn).
// ─────────────────────────────────────────────────────────────────────────────

function agentLabel(agent) {
  const map = {
    antigravity: 'Antigravity',
    codex: 'Codex',
    claude: 'Claude',
    opencode: 'OpenCode',
    cursor: 'Cursor',
    pi: 'Pi'
  }
  return map[String(agent || '').toLowerCase()] || agent || ''
}

function relativeTime(at) {
  if (!at) return ''
  const diff = Date.now() - at
  if (diff < 60_000) return '刚刚'
  if (diff < 3_600_000) return `${Math.floor(diff / 60_000)} 分钟前`
  if (diff < 86_400_000) return `${Math.floor(diff / 3_600_000)} 小时前`
  return `${Math.floor(diff / 86_400_000)} 天前`
}

/**
 * One review card, laid out exactly like the「对话审查看板」ReviewCardView:
 * title + 需你拍板/待审查 badge, workspace/agent + relative time, the last reply preview,
 * then the action row 确认完成 / 去查看 / 回复 / 看全文, and an inline reply box.
 * The expanded full text is read from `state.expandedReview` (keyed by session id).
 */
function reviewCardHtml(row, opts) {
  const needsDecision = row.needsDecision === true
  const isRead = row.bucket === 'read'
  const displayTime = row.readAt || row.reviewSinceAt || row.updatedAt || 0
  const busy = Boolean(state_of(opts).busyReviewIds[row.id])
  const expanded = state_of(opts).expandedReview
  const isExpanded = expanded.id === row.id
  const cardCls = isRead ? 'read' : needsDecision ? 'decision' : 'pending'
  const badgeCls = isRead ? 'neutral' : needsDecision ? 'danger' : 'warning'
  const badgeLabel = isRead ? '已阅' : needsDecision ? '需你拍板' : '待审查'
  let html = `<div class="review-card ${cardCls}" data-review-id="${escapeHtml(row.id)}">`
  html += `<div class="review-card-top">`
  html += `<span class="review-card-title" title="${escapeHtml(row.title || row.id)}">${escapeHtml(row.title || row.id)}</span>`
  html += `<span class="review-badge ${badgeCls}">${badgeLabel}</span>`
  html += `</div>`
  html += `<div class="review-card-sub">`
  html += `<span class="review-ws">${escapeHtml(row.workspace || '')} / ${escapeHtml(agentLabel(row.agent))}</span>`
  if (displayTime > 0) html += `<span class="review-time">${escapeHtml(relativeTime(displayTime))}</span>`
  html += `</div>`
  if (opts?.owner) html += `<div class="review-owner">${escapeHtml(opts.owner)}</div>`

  // Last-reply preview OR the expanded full text.
  if (isExpanded) {
    html += `<div class="review-detail">`
    if (expanded.loading) html += `<div class="review-detail-loading">读取完整回复…</div>`
    else html += `<pre class="review-detail-text">${escapeHtml(expanded.text || '（暂无回复内容）')}</pre>`
    html += `</div>`
  } else if (row.replyPreview) {
    html += `<div class="review-preview">${escapeHtml(row.replyPreview.slice(0, 180))}</div>`
  }

  html += `<div class="review-card-actions">`
  if (isRead) {
    // 已阅: only 移回待审 + 去查看/看全文 — it is acknowledged, not pending.
    html += `<button type="button" class="rb-btn outline" data-review-unread="${escapeHtml(row.id)}" ${busy ? 'disabled' : ''}><span class="rb-ic">↺</span>移回待审</button>`
  } else {
    if (!needsDecision) {
      html += `<button type="button" class="rb-btn success" data-review-complete="${escapeHtml(row.id)}" ${busy ? 'disabled' : ''}><span class="rb-ic">✓</span>确认完成</button>`
      html += `<button type="button" class="rb-btn outline" data-review-mark-read="${escapeHtml(row.id)}" ${busy ? 'disabled' : ''}><span class="rb-ic">◔</span>已阅</button>`
    }
  }
  html += `<button type="button" class="rb-btn ${needsDecision ? 'danger' : 'outline'}" data-review-open="${escapeHtml(row.id)}" ${busy ? 'disabled' : ''}><span class="rb-ic">↗</span>${needsDecision ? '去处理' : '去查看'}</button>`
  if (row.kind === 'chat' && !isRead) {
    html += `<button type="button" class="rb-btn ghost" data-review-reply-toggle="${escapeHtml(row.id)}" ${busy ? 'disabled' : ''}><span class="rb-ic">✎</span>回复</button>`
  }
  html += `<button type="button" class="rb-btn ghost" data-review-view="${escapeHtml(row.id)}" ${busy ? 'disabled' : ''}>${isExpanded ? '收起摘要' : '看全文'}</button>`
  html += `</div>`

  if (state_of(opts).replyingId === row.id) {
    html += `<div class="review-reply-row">`
    html += `<textarea class="reply-input" id="replyInput" rows="2" placeholder="输入回复，⌘↵ 发送" aria-label="快捷回复"></textarea>`
    html += `<button type="button" class="rb-btn accent" data-reply-send="${escapeHtml(row.id)}" ${busy ? 'disabled' : ''}>发送</button>`
    html += `</div>`
  }
  html += `</div>`
  return html
}

// `opts` carries the live panel transient state (busy / expanded / replying) so the pure
// renderer stays synchronous; panel.js passes `state` through here.
function state_of(opts) {
  const s = (opts && opts.state) || {}
  return {
    busyReviewIds: s.busyReviewIds || {},
    expandedReview: s.expandedReview || { id: null, loading: false, text: '' },
    replyingId: s.replyingId ?? null
  }
}

/** 待审查 popup: the pending-review cards for ONE Bot or project card. */
export function renderReviewModalHtml(plus, kind, id, ownerNames, panelState) {
  const rows = reviewCardsForOwner(plus, kind, id)
  const label = ownerLabel(plus, cardOwnerKey(kind, id), ownerNames) || id
  let html = `<div class="modal-head">`
  html += `<span class="modal-head-left"><span class="modal-title">待我审查</span><span class="modal-count-badge ${rows.length ? 'warning' : 'success'}">待审 ${rows.length}</span></span>`
  html += `<span class="modal-head-scope">${escapeHtml(label)}</span>`
  html += `<button type="button" class="danger-btn" data-close-modal="1">关闭</button>`
  html += `</div>`
  if (!rows.length) {
    html += `<div class="review-empty"><div class="review-empty-icon">✓</div><div class="review-empty-title">暂无待审查对话</div><div class="review-empty-desc">助手回复后会自动停在这里，直到你回复或手动点「确认完成」。</div></div>`
    return html
  }
  html += `<div class="review-list">`
  for (const row of rows) html += reviewCardHtml(row, { state: panelState })
  html += `</div>`
  return html
}

/** 所有待审 popup: every pending review across all Bots and projects, owner labeled.
 *  Filter: 待审 / 已阅 — 已阅 is hidden by default (owner: 「默认过滤已阅」). */
export function renderAllReviewsModalHtml(plus, panelState) {
  const filter = panelState?.allReviewFilter === 'read' ? 'read' : 'review'
  const pendingRows = allReviewRows(plus)
  const readRows = allReviewRows(plus, { includeRead: true }).filter((c) => c.bucket === 'read')
  const rows = filter === 'read' ? readRows : pendingRows
  const pendingCount = pendingRows.length
  const readCount = readRows.length
  const names = projectOwnerNames(plus)
  let html = `<div class="modal-head">`
  html += `<span class="modal-head-left"><span class="modal-title">所有待审</span>`
  html += `<span class="modal-count-badge ${pendingCount ? 'warning' : 'success'}">待审 ${pendingCount}</span>`
  html += `<span class="modal-count-badge neutral">已阅 ${readCount}</span>`
  html += `</span>`
  html += `<button type="button" class="danger-btn" data-close-modal="1">关闭</button>`
  html += `</div>`
  // Filter chips: 待审 (default) / 已阅.
  html += `<div class="review-filter-row" role="tablist" aria-label="筛选待审">`
  html += `<button type="button" class="review-filter-chip ${filter === 'review' ? 'active' : ''}" data-allreview-filter="review" role="tab" aria-selected="${filter === 'review'}">待审 ${pendingCount}</button>`
  html += `<button type="button" class="review-filter-chip ${filter === 'read' ? 'active' : ''}" data-allreview-filter="read" role="tab" aria-selected="${filter === 'read'}">已阅 ${readCount}</button>`
  html += `</div>`
  if (!rows.length) {
    html += filter === 'read'
      ? `<div class="review-empty"><div class="review-empty-icon">◔</div><div class="review-empty-title">暂无已阅对话</div><div class="review-empty-desc">点「已阅」的对话会留在这里，随时可以移回待审。</div></div>`
      : `<div class="review-empty"><div class="review-empty-icon">✓</div><div class="review-empty-title">暂无待审查对话</div><div class="review-empty-desc">所有 Bot 与项目都已处理完毕。</div></div>`
    return html
  }
  html += `<div class="review-list">`
  for (const row of rows) {
    const ownerKey = plus?.ownerBySessionId?.[row.id] || ''
    html += reviewCardHtml(row, { owner: ownerLabel(plus, ownerKey, names), state: panelState })
  }
  html += `</div>`
  return html
}

/**
 * 会话 popup: shows MORE sessions and MORE of each message.
 *  · every LIVE session the card owns (review data): title + state + wrapped multi-line reply,
 *  · PLUS — for a Bot card — its own chat history (bots.listChats), showing the last asked AND
 *    the last said (question + answer), so the popup lists far more than the live review rows.
 * Each row has a right-side「查看」button into the detail popup.
 */
export function renderSessionsModalHtml(state, kind, id, ownerNames) {
  const plus = state.plus
  const liveRows = sessionsForOwner(plus, kind, id)
  const chatHist = kind === 'bot' ? (state.sessionChats || {}) : {}
  const historyChats = Array.isArray(chatHist.chats)
    ? chatHist.chats.filter((c) => c && c.id && !isGroupMemberProxySessionId(c.id))
    : []
  const liveIds = new Set(liveRows.map((r) => r.id))
  const extraChats = historyChats.filter((c) => !liveIds.has(c.id))
  const label = ownerLabel(plus, cardOwnerKey(kind, id), ownerNames) || id
  const total = liveRows.length + extraChats.length

  let html = `<div class="modal-head">`
  html += `<span class="modal-head-left"><span class="modal-title">会话</span><span class="modal-count-badge neutral">${total} 条</span></span>`
  html += `<span class="modal-head-scope">${escapeHtml(label)}</span>`
  html += `<button type="button" class="danger-btn" data-close-modal="1">关闭</button>`
  html += `</div>`

  if (chatHist.loading && !liveRows.length) {
    html += `<div class="review-empty"><div class="review-empty-title">正在拉取会话…</div></div>`
    return html
  }
  if (!total) {
    html += `<div class="review-empty"><div class="review-empty-title">暂无会话</div><div class="review-empty-desc">${escapeHtml(chatHist.error || '')}</div></div>`
    return html
  }

  html += `<div class="session-list">`
  // Live sessions first (richest: state + full reply preview), then extra history chats.
  for (const row of liveRows) {
    const stateLabel = row.needsDecision ? '需你拍板' : row.bucket === 'review' ? '待审查' : row.bucket === 'working' ? '进行中' : '已完成'
    const tone = row.needsDecision ? 'danger' : row.bucket === 'review' ? 'warning' : row.bucket === 'working' ? 'accent' : 'neutral'
    html += `<div class="session-card" data-session-id="${escapeHtml(row.id)}">`
    html += `<div class="session-card-top">`
    html += `<span class="review-card-title" title="${escapeHtml(row.title || row.id)}">${escapeHtml(row.title || row.id)}</span>`
    html += `<span class="review-badge ${tone}">${escapeHtml(stateLabel)}</span>`
    html += `</div>`
    html += `<div class="review-card-sub">`
    html += `<span class="review-ws">${escapeHtml(row.workspace || '')} / ${escapeHtml(agentLabel(row.agent))}</span>`
    if (row.updatedAt) html += `<span class="review-time">${escapeHtml(relativeTime(row.updatedAt))}</span>`
    html += `</div>`
    if (row.replyPreview) html += `<div class="session-preview">${escapeHtml(row.replyPreview.slice(0, 320))}</div>`
    html += `<div class="session-card-foot">`
    html += `<button type="button" class="rb-btn ghost" data-review-view="${escapeHtml(row.id)}">看全文</button>`
    html += `<button type="button" class="mini-btn view-btn" data-session-view="${escapeHtml(row.id)}" data-card-kind="${kind}" title="打开该会话">查看</button>`
    html += `</div>`
    html += `</div>`
  }
  for (const chat of extraChats) {
    const asked = chat.lastAsked || ''
    const said = chat.lastSaid || ''
    html += `<div class="session-card history" data-session-id="${escapeHtml(chat.id)}">`
    html += `<div class="session-card-top">`
    html += `<span class="review-card-title" title="${escapeHtml(chat.title || chat.id)}">${escapeHtml(chat.title || chat.id)}</span>`
    if (chat.home) html += `<span class="chat-home-tag">Home</span>`
    if (chat.closed) html += `<span class="review-badge neutral">已关闭</span>`
    html += `</div>`
    if (asked) html += `<div class="session-msg"><span class="session-msg-tag q">问</span><span class="session-msg-text">${escapeHtml(asked.slice(0, 260))}</span></div>`
    if (said) html += `<div class="session-msg"><span class="session-msg-tag a">答</span><span class="session-msg-text">${escapeHtml(said.slice(0, 360))}</span></div>`
    if (!asked && !said) html += `<div class="session-preview">（暂无消息）</div>`
    html += `<div class="session-card-foot">`
    html += `<button type="button" class="mini-btn view-btn" data-open-chat-id="${escapeHtml(chat.id)}" data-card-kind="${kind}" title="打开该会话">查看</button>`
    html += `</div>`
    html += `</div>`
  }
  html += `</div>`
  return html
}

/** Session detail popup: full last reply + in-place reply box, styled like the review card. */
export function renderSessionDetailHtml(state, sessionId) {
  const detail = state.sessionDetail
  const row = (state.plus?.reviewCards || []).find((c) => c.id === sessionId)
  const stateLabel = row?.needsDecision ? '需你拍板' : row?.bucket === 'review' ? '待审查' : row?.bucket === 'working' ? '进行中' : '已完成'
  const tone = row?.needsDecision ? 'danger' : row?.bucket === 'review' ? 'warning' : row?.bucket === 'working' ? 'accent' : 'neutral'
  let html = `<div class="modal-head">`
  html += `<span class="modal-head-left"><span class="modal-title">会话详情</span><span class="review-badge ${tone}">${escapeHtml(stateLabel)}</span></span>`
  html += `<button type="button" class="danger-btn" data-close-modal="1">关闭</button>`
  html += `</div>`
  html += `<div class="detail-title-line">${escapeHtml(row?.title || sessionId)}</div>`
  if (row?.workspace) html += `<div class="review-card-sub"><span class="review-ws">${escapeHtml(row.workspace)} / ${escapeHtml(agentLabel(row.agent))}</span></div>`
  html += `<div class="detail-body">`
  if (detail?.loading) {
    html += `<div class="review-detail-loading">读取完整回复…</div>`
  } else if (detail?.error) {
    html += `<div class="review-detail-loading">${escapeHtml(detail.error)}</div>`
  } else {
    html += `<pre class="review-detail-text">${escapeHtml(detail?.text || row?.replyPreview || '（暂无回复内容）')}</pre>`
  }
  html += `</div>`
  html += `<div class="detail-reply">`
  html += `<textarea class="reply-input" id="replyInput" rows="3" placeholder="原地回复该会话…" aria-label="回复内容"></textarea>`
  html += `<div class="detail-actions">`
  html += `<button type="button" class="rb-btn accent" data-reply-send="${escapeHtml(sessionId)}">回复</button>`
  html += `<button type="button" class="rb-btn success" data-review-complete="${escapeHtml(sessionId)}">确认完成</button>`
  html += `</div>`
  html += `</div>`
  return html
}
