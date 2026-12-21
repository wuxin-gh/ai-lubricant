// Browser frame controller for Bot Command Center PLUS (HTML panel).
// Starts from the original「Bot 指挥台」panel.js and ADDS the plus.* features:
//   · card body no longer opens anything; a dedicated「跳转」button does,
//   · two clickable numbers per card (待审查 / 会话) open popups,
//   · project cards drawn like Bot cards under their own「项目」sections,
//   ·「所有待审」in the header summarizes every Bot + project.
import {
  botOpenError,
  buildListChatsPayload,
  buildOpenChatPayload,
  buildOpenGroupChatPayload,
  createInitialPanelState,
  findPanelBot,
  getAllBotsFromSnapshot,
  getVisibleSections,
  ownerLabel,
  plusState,
  projectOwnerNames,
  renderAllReviewsModalHtml,
  renderChatsDrawerHtml,
  renderManagerHtml,
  renderReviewModalHtml,
  renderSectionsHtml,
  renderSessionDetailHtml,
  renderSessionsModalHtml,
  selectPanelWorkspace,
  toggleDraftMembership
} from './panel-core.js'

const STORAGE_COLLAPSED_KEY = 'ui.collapsedGroups'

const state = createInitialPanelState()
state.plus = plusState(null)
// Popup state: null | { mode: 'reviews' | 'sessions' | 'detail' | 'all-reviews', kind, id, sessionId }
state.modal = null
state.modalOwnerNames = {}
state.sessionDetail = null
// Review-card transient state (matches the 审查看板 card: per-card 看全文 / 回复 / busy).
state.expandedReview = { id: null, loading: false, text: '' }
state.replyingId = null
state.busyReviewIds = {}
// 所有待审 filter: 'review' (default) | 'read'.
state.allReviewFilter = 'review'
// 会话 popup: the bot's own chat history (bots.listChats) merged with live review sessions,
// so the popup lists MORE sessions and shows both the ask and the answer.
state.sessionChats = { botName: '', host: 'local', loading: false, error: '', chats: [] }
// Bot name whose own chat history the open 会话 popup loaded (null for non-Bot owners).
state.sessionsChatBot = null

const elRefreshBtn = document.getElementById('refreshBtn')
const elFloatBtn = document.getElementById('floatBtn')
const elManagerBtn = document.getElementById('managerBtn')
const elReviewsBtn = document.getElementById('reviewsBtn')
const elReviewsBtnCount = document.getElementById('reviewsBtnCount')
const elPanelScroll = document.getElementById('panelScroll')
const elChatsDrawer = document.getElementById('chatsDrawer')
const elManagerDrawer = document.getElementById('managerDrawer')
const elManagerList = document.getElementById('managerList')
const elNewGroupIcon = document.getElementById('newGroupIcon')
const elNewGroupName = document.getElementById('newGroupName')
const elAddGroupBtn = document.getElementById('addGroupBtn')
const elSaveGroupsBtn = document.getElementById('saveGroupsBtn')
const elCloseManagerBtn = document.getElementById('closeManagerBtn')
const elToast = document.getElementById('toast')
const elModal = document.getElementById('modal')
const elModalScrim = document.getElementById('modalScrim')

let toastTimer = null
let openSequence = 0
let focusedWorkspace

function showToast(message, isError = false) {
  if (!elToast) return
  elToast.textContent = message
  elToast.classList.toggle('error', isError)
  elToast.classList.remove('hidden')
  if (toastTimer) clearTimeout(toastTimer)
  toastTimer = setTimeout(() => {
    elToast.classList.add('hidden')
  }, 3200)
}

function persistCollapsed() {
  if (typeof orca === 'undefined' || !orca?.storage) return
  void orca.storage.set(STORAGE_COLLAPSED_KEY, { ...state.collapsed }).catch(() => {})
}

/**
 * Guard against an empty-looking panel: a click on a group header toggles collapse, and a stray
 * click used to leave every section collapsed so the whole Bot list vanished. If every section that
 * has members is collapsed, expand those sections instead of rendering an empty panel.
 * Returns true when it changed something (the caller then persists the repair).
 */
function expandAllCollapsedWithMembers() {
  if (!state.snapshot) return false
  let sections = []
  try {
    sections = getVisibleSections(state.snapshot, state) || []
  } catch {
    return false
  }
  const withMembers = sections.filter((section) => (section.bots || []).length > 0)
  if (withMembers.length === 0) return false
  const allCollapsed = withMembers.every((section) => Boolean(state.collapsed[section.id]))
  if (!allCollapsed) return false
  for (const section of withMembers) delete state.collapsed[section.id]
  return true
}

function botFromCard(card) {
  return findPanelBot(state.snapshot, card?.getAttribute('data-open-bot'), card?.getAttribute('data-bot-host'))
}

function findGroupById(groupId) {
  return (state.snapshot?.groups || state.snapshot?.teams || []).find((g) => g.id === groupId) || null
}

function handleGroupClick(target) {
  const button = target.closest('[data-open-group]')
  if (!button) return false
  const group = findGroupById(button.dataset.openGroup)
  if (group) void openGroup(group)
  else showToast('未找到对应的群组，请刷新后重试。', true)
  return true
}

// ── Snapshots: the original bots snapshot plus the worker's plus.* half ─────────

function acceptPlus(plusSnapshot) {
  if (!plusSnapshot || typeof plusSnapshot !== 'object') return
  state.plus = plusState(plusSnapshot)
  state.modalOwnerNames = projectOwnerNames(state.plus)
}

function acceptSnapshot(snapshot) {
  if (snapshot?.avatarAssets && typeof snapshot.avatarAssets === 'object') {
    Object.assign(state.avatarCache, snapshot.avatarAssets)
  }
  state.snapshot = snapshot
  // Self-heal an all-collapsed panel once the roster is known (a stray header click could
  // previously leave every group collapsed, which made all Bots look deleted).
  if (expandAllCollapsedWithMembers()) persistCollapsed()
  const workspaceId = focusedWorkspace === undefined ? snapshot.activeWorkspaceId : focusedWorkspace
  if (workspaceId !== undefined) selectPanelWorkspace(state, workspaceId)
}

function syncSelection() {
  if (!elPanelScroll) return
  for (const card of elPanelScroll.querySelectorAll('[data-open-bot]')) {
    card.classList.toggle('selected', card.dataset.openBot === state.selectedBotId &&
      card.dataset.botHost === state.selectedBotHost)
  }
  for (const button of elPanelScroll.querySelectorAll('[data-open-group]')) {
    button.closest('.group-header-a')?.classList.toggle('selected', button.dataset.openGroup === state.selectedGroupId)
  }
}

function hasMissingAvatarAssets(snapshot) {
  const allBots = getAllBotsFromSnapshot(snapshot)
  for (const bot of allBots) {
    if (bot.avatarKey && !snapshot?.avatarAssets?.[bot.avatarKey] && !state.avatarCache[bot.avatarKey]) {
      return true
    }
  }
  return false
}

// ── Popups ────────────────────────────────────────────────────────────────────

function renderModal() {
  if (!elModal || !elModalScrim) return
  const modal = state.modal
  if (!modal) {
    elModal.classList.add('hidden')
    elModalScrim.classList.add('hidden')
    elModal.innerHTML = ''
    return
  }
  elModal.classList.remove('hidden')
  elModalScrim.classList.remove('hidden')
  const scrollTop = elModal.scrollTop
  if (modal.mode === 'all-reviews') {
    elModal.innerHTML = renderAllReviewsModalHtml(state.plus, state)
  } else if (modal.mode === 'reviews') {
    elModal.innerHTML = renderReviewModalHtml(state.plus, modal.kind, modal.id, state.modalOwnerNames, state)
  } else if (modal.mode === 'sessions') {
    elModal.innerHTML = renderSessionsModalHtml(state, modal.kind, modal.id, state.modalOwnerNames, state)
  } else if (modal.mode === 'detail') {
    elModal.innerHTML = renderSessionDetailHtml(state, modal.sessionId)
  }
  // Re-rendering replaces innerHTML; restore the scroll so actions don't jump the list.
  elModal.scrollTop = scrollTop
}

function openReviewsModal(kind, id) {
  state.modal = { mode: 'reviews', kind, id }
  state.expandedReview = { id: null, loading: false, text: '' }
  state.replyingId = null
  renderModal()
}

/** The Bot whose own chat history the 会话 popup should also load, or null (non-Bot owners). */
function sessionsChatBotFor(kind, id) {
  if (kind === 'bot') {
    return getAllBotsFromSnapshot(state.snapshot).find((b) => b.name === id) || { name: id, host: 'local' }
  }
  // A「未关联」Bot owner (kind `other`, card id = Bot name) also has Bot chats to list.
  if (kind === 'other') {
    const bot = getAllBotsFromSnapshot(state.snapshot).find((b) => b.name === id)
    if (bot) return bot
  }
  return null
}

function openSessionsModal(kind, id) {
  state.modal = { mode: 'sessions', kind, id }
  state.sessionChats = { botName: '', host: 'local', loading: false, error: '', chats: [] }
  // Remember which Bot (if any) this popup belongs to, so its own chat-history rows are only
  // wired to `bots.openChat` inside a 会话 popup that actually listed Bot chats.
  const chatBot = sessionsChatBotFor(kind, id)
  state.sessionsChatBot = chatBot ? chatBot.name : null
  renderModal()
  // For a Bot card (or an unlinked Bot owner), also pull its own chat history so the popup lists
  // every session (bots.listChats) on top of the live review sessions.
  if (chatBot) void loadBotChats(chatBot.name)
}

async function loadBotChats(botName) {
  const bot = getAllBotsFromSnapshot(state.snapshot).find((b) => b.name === botName)
  const host = bot?.host || 'local'
  state.sessionChats = { botName, host, loading: true, error: '', chats: [] }
  renderModal()
  try {
    const res = await request('bots.listChats', { botName, host, includeAll: true })
    if (state.modal?.mode !== 'sessions' || state.modal.id !== botName) return
    state.sessionChats = {
      botName,
      host,
      loading: false,
      error: res?.ok === false ? res.message || '读取会话列表失败' : '',
      chats: Array.isArray(res?.chats) ? res.chats : []
    }
  } catch (err) {
    if (state.modal?.mode !== 'sessions' || state.modal.id !== botName) return
    state.sessionChats = { botName, host, loading: false, error: `读取会话列表失败：${err?.message || String(err)}`, chats: [] }
  }
  renderModal()
}

function closeModal() {
  state.modal = null
  state.sessionDetail = null
  state.expandedReview = { id: null, loading: false, text: '' }
  state.replyingId = null
  renderModal()
}

async function request(name, input) {
  if (typeof orca === 'undefined' || !orca?.plugin) throw new Error('面板未连接插件')
  return orca.plugin.request(name, input)
}

// 「看全文 / 收起摘要」 on a review card, exactly like the 审查看板 card.
async function toggleReviewDetail(sessionId) {
  if (state.expandedReview.id === sessionId) {
    state.expandedReview = { id: null, loading: false, text: '' }
    renderModal()
    return
  }
  const row = (state.plus?.reviewCards || []).find((c) => c.id === sessionId)
  state.expandedReview = { id: sessionId, loading: true, text: row?.replyPreview || '' }
  renderModal()
  try {
    const res = await request('plus.card.detail', { id: sessionId })
    if (state.expandedReview.id !== sessionId) return
    state.expandedReview = {
      id: sessionId,
      loading: false,
      text: res?.ok === false ? res.error || '读取失败' : res?.text || row?.replyPreview || '（暂无回复内容）'
    }
  } catch (err) {
    if (state.expandedReview.id !== sessionId) return
    state.expandedReview = { id: sessionId, loading: false, text: `读取失败：${err?.message || String(err)}` }
  }
  renderModal()
}

function toggleReviewReply(sessionId) {
  state.replyingId = state.replyingId === sessionId ? null : sessionId
  renderModal()
  if (state.replyingId === sessionId) {
    const input = elModal?.querySelector('#replyInput')
    if (input) input.focus()
  }
}

async function openSessionDetail(sessionId) {
  state.sessionDetail = { loading: true, text: '', error: '' }
  state.modal = { mode: 'detail', sessionId }
  renderModal()
  try {
    const res = await request('plus.card.detail', { id: sessionId })
    if (state.modal?.mode !== 'detail' || state.modal.sessionId !== sessionId) return
    state.sessionDetail = { loading: false, text: res?.text || '', error: res?.ok === false ? res.error || '读取全文失败' : '' }
  } catch (err) {
    if (state.modal?.mode !== 'detail' || state.modal.sessionId !== sessionId) return
    state.sessionDetail = { loading: false, text: '', error: `读取全文失败：${err?.message || String(err)}` }
  }
  renderModal()
}

async function openSessionFocus(sessionId) {
  try {
    const res = await request('plus.card.open', { id: sessionId })
    if (res?.message) showToast(res.message, res.ok === false)
  } catch (err) {
    showToast(`打开会话失败：${err?.message || String(err)}`, true)
  }
}

async function completeReview(sessionId) {
  state.busyReviewIds = { ...state.busyReviewIds, [sessionId]: true }
  renderModal()
  try {
    const res = await request('plus.card.complete', { id: sessionId })
    if (!res?.ok) {
      showToast(res?.message || '无法确认完成', true)
    } else {
      showToast(res.message || '已确认完成')
      if (state.expandedReview.id === sessionId) state.expandedReview = { id: null, loading: false, text: '' }
      if (res.snapshot) acceptPlus(res.snapshot)
    }
  } catch (err) {
    showToast(`确认完成失败：${err?.message || String(err)}`, true)
  } finally {
    const next = { ...state.busyReviewIds }
    delete next[sessionId]
    state.busyReviewIds = next
    render()
  }
}

async function markReviewRead(sessionId) {
  state.busyReviewIds = { ...state.busyReviewIds, [sessionId]: true }
  renderModal()
  try {
    const res = await request('plus.card.markRead', { id: sessionId })
    if (!res?.ok) showToast(res?.message || '无法标记已阅', true)
    else {
      showToast(res.message || '已标记为已阅')
      if (res.snapshot) acceptPlus(res.snapshot)
    }
  } catch (err) {
    showToast(`标记已阅失败：${err?.message || String(err)}`, true)
  } finally {
    const next = { ...state.busyReviewIds }
    delete next[sessionId]
    state.busyReviewIds = next
    render()
  }
}

async function unreadReview(sessionId) {
  state.busyReviewIds = { ...state.busyReviewIds, [sessionId]: true }
  renderModal()
  try {
    const res = await request('plus.card.unread', { id: sessionId })
    if (!res?.ok) showToast(res?.message || '无法移回待审', true)
    else {
      showToast(res.message || '已移回待审')
      if (res.snapshot) acceptPlus(res.snapshot)
    }
  } catch (err) {
    showToast(`移回待审失败：${err?.message || String(err)}`, true)
  } finally {
    const next = { ...state.busyReviewIds }
    delete next[sessionId]
    state.busyReviewIds = next
    render()
  }
}

async function sendReply(sessionId) {
  const input = elModal?.querySelector('#replyInput')
  const text = (input?.value || '').trim()
  if (!text) {
    showToast('请输入回复内容', true)
    return
  }
  state.busyReviewIds = { ...state.busyReviewIds, [sessionId]: true }
  renderModal()
  try {
    const res = await request('plus.card.reply', { id: sessionId, text })
    if (!res?.ok) {
      showToast(res?.message || '发送回复失败', true)
    } else {
      showToast(res.message || '已回复')
      state.replyingId = null
      if (res.snapshot) acceptPlus(res.snapshot)
    }
  } catch (err) {
    showToast(`发送回复失败：${err?.message || String(err)}`, true)
  } finally {
    const next = { ...state.busyReviewIds }
    delete next[sessionId]
    state.busyReviewIds = next
    render()
  }
}

function applyPlusSnapshot(plusSnapshot) {
  acceptPlus(plusSnapshot)
  render()
}

// ── Rendering ─────────────────────────────────────────────────────────────────

function render() {
  elManagerBtn?.classList.toggle('active', state.managerOpen)
  if (elReviewsBtnCount) {
    const total = state.plus?.allReviewCount || 0
    elReviewsBtnCount.textContent = String(total)
    elReviewsBtnCount.classList.toggle('has-items', total > 0)
  }
  elReviewsBtn?.classList.toggle('active', state.modal?.mode === 'all-reviews')

  if (elPanelScroll) {
    const sections = getVisibleSections(state.snapshot, state)
    elPanelScroll.innerHTML = renderSectionsHtml(sections, state)
  }

  if (elChatsDrawer) {
    if (state.expandedChatsBot) {
      elChatsDrawer.classList.remove('hidden')
      elChatsDrawer.innerHTML = renderChatsDrawerHtml(state)
    } else {
      elChatsDrawer.classList.add('hidden')
      elChatsDrawer.innerHTML = ''
    }
  }

  if (elManagerDrawer) {
    elManagerDrawer.classList.toggle('hidden', !state.managerOpen)
    if (state.managerOpen && elManagerList) {
      elManagerList.innerHTML = renderManagerHtml(
        state.draftGroups,
        getAllBotsFromSnapshot(state.snapshot),
        state.snapshot,
        state.avatarCache
      )
    }
  }

  renderModal()
}

async function fetchSnapshot(force = false) {
  if (typeof orca === 'undefined' || !orca?.plugin) return
  elRefreshBtn?.classList.add('spinning')
  try {
    const [snapshot, plusSnapshot] = await Promise.all([
      orca.plugin.request('bots.snapshot', { force: Boolean(force) }),
      request('plus.snapshot', { force: Boolean(force) }).catch(() => null)
    ])
    acceptSnapshot(snapshot)
    acceptPlus(plusSnapshot)
    state.loading = false
    if (!state.managerOpen) {
      state.draftGroups = (snapshot.customGroups || []).map((g) => ({ ...g, botIds: [...g.botIds] }))
    }
    render()
  } catch {
    state.loading = false
    render()
    if (state.snapshot) showToast('读取 Bot 列表失败，请稍后刷新。', true)
  } finally {
    elRefreshBtn?.classList.remove('spinning')
  }
}

async function openBot(bot, chatId) {
  const error = botOpenError(bot, chatId)
  if (error) {
    showToast(error, true)
    return
  }
  if (typeof orca === 'undefined' || !orca?.plugin) return
  const sequence = ++openSequence
  try {
    const payload = buildOpenChatPayload(bot, chatId)
    const res = await orca.plugin.request('bots.openChat', payload)
    if (sequence !== openSequence) return
    if (!res?.ok) {
      showToast(res?.message || `无法打开「${bot.name}」的会话`, true)
      return
    }
    state.selectedBotId = bot.id
    state.selectedBotHost = bot.host
    state.selectedGroupId = null
    if (res.workspaceId) focusedWorkspace = res.workspaceId
    syncSelection()
    if (res.message) showToast(res.message)
  } catch (err) {
    if (sequence !== openSequence) return
    showToast(`打开会话失败：${err?.message || String(err)}`, true)
  }
}

/** The「跳转」button: opens a Bot's main workspace, or a Project's workspace. */
async function jumpToCard(kind, id) {
  const sequence = ++openSequence
  try {
    const res = await request('plus.jump', { kind, id })
    if (sequence !== openSequence) return
    if (!res?.ok) {
      showToast(res?.message || '跳转失败', true)
      return
    }
    if (res.message) showToast(res.message)
    if (kind === 'bot') {
      const bot = getAllBotsFromSnapshot(state.snapshot).find((b) => b.name === id)
      if (bot) {
        state.selectedBotId = bot.id
        state.selectedBotHost = bot.host
        state.selectedGroupId = null
        syncSelection()
      }
    }
  } catch (err) {
    if (sequence !== openSequence) return
    showToast(`跳转失败：${err?.message || String(err)}`, true)
  }
}

async function openGroup(group) {
  if (!group || typeof orca === 'undefined' || !orca?.plugin) return
  const sequence = ++openSequence
  try {
    const payload = buildOpenGroupChatPayload(group)
    const res = await orca.plugin.request('bots.openGroupChat', payload)
    if (sequence !== openSequence) return
    if (res?.ok) {
      state.selectedGroupId = group.id
      state.selectedBotId = null
      state.selectedBotHost = null
      if (res.workspaceId) focusedWorkspace = res.workspaceId
      syncSelection()
    } else {
      showToast(res?.message || `无法打开「${group.name}」群聊`, true)
    }
  } catch (err) {
    if (sequence !== openSequence) return
    showToast(`打开群聊失败：${err?.message || String(err)}`, true)
  }
}

async function toggleBotChats(bot) {
  if (!bot || typeof orca === 'undefined' || !orca?.plugin) return
  if (state.expandedChatsBot?.id === bot.id && state.expandedChatsBot.host === bot.host) {
    state.expandedChatsBot = null
    state.expandedChats = []
    state.expandedChatsError = ''
    render()
    return
  }

  state.expandedChatsBot = bot
  state.expandedChats = []
  state.expandedChatsError = ''
  state.expandedChatsLoading = true
  render()

  try {
    const payload = buildListChatsPayload(bot)
    const res = await orca.plugin.request('bots.listChats', payload)
    if (state.expandedChatsBot !== bot) return
    state.expandedChatsLoading = false
    if (res?.ok) {
      state.expandedChats = res.chats || []
    } else {
      state.expandedChatsError = res?.message || '拉取会话失败'
    }
  } catch {
    if (state.expandedChatsBot !== bot) return
    state.expandedChatsLoading = false
    state.expandedChatsError = '读取会话列表失败，请稍后刷新。'
  }
  render()
}

function openManager() {
  state.managerOpen = !state.managerOpen
  if (state.managerOpen) {
    state.draftGroups = (state.snapshot?.customGroups || []).map((g) => ({
      ...g,
      botIds: [...g.botIds]
    }))
  }
  render()
}

async function saveDraftGroups() {
  if (typeof orca === 'undefined' || !orca?.plugin) return
  try {
    const cleaned = state.draftGroups
      .map((g) => ({
        id: g.id,
        name: (g.name || '').trim(),
        icon: (g.icon || '👥').trim() || '👥',
        botIds: [...g.botIds]
      }))
      .filter((g) => g.name.length > 0)

    const res = await orca.plugin.request('bots.saveCustomGroups', { groups: cleaned })
    if (!res?.ok || !res.snapshot) {
      showToast(res?.message || '无法确认自定义分组是否已保存，请刷新核对。', true)
      return
    }
    acceptSnapshot(res.snapshot)
    state.draftGroups = (res.snapshot.customGroups || []).map((g) => ({ ...g, botIds: [...g.botIds] }))
    state.managerOpen = false
    render()
    showToast('自定义分组已保存')
  } catch (err) {
    showToast(`保存自定义分组失败，${err?.message || String(err)}`, true)
  }
}

// ── Static bindings ───────────────────────────────────────────────────────────

elRefreshBtn?.addEventListener('click', () => {
  void fetchSnapshot(true)
})

function showFloatStatus({ connected }) {
  if (!elFloatBtn) return
  elFloatBtn.classList.toggle('active', connected)
  elFloatBtn.title = connected ? '小窗已打开，点击展开并置前' : '打开并展开小窗'
}

elFloatBtn?.addEventListener('click', async () => {
  if (typeof orca === 'undefined' || !orca?.plugin) return
  try {
    const res = await orca.plugin.request('bots.openFloatWindow')
    if (!res?.ok) {
      showToast(res?.message || '无法打开小窗', true)
    }
  } catch (err) {
    showToast(`打开小窗失败：${err?.message || String(err)}`, true)
  }
})

elManagerBtn?.addEventListener('click', openManager)
elCloseManagerBtn?.addEventListener('click', () => {
  state.managerOpen = false
  render()
})

elReviewsBtn?.addEventListener('click', () => {
  if (state.modal?.mode === 'all-reviews') {
    closeModal()
    return
  }
  state.modal = { mode: 'all-reviews' }
  renderModal()
})

elAddGroupBtn?.addEventListener('click', () => {
  const name = (elNewGroupName?.value || '').trim()
  const icon = (elNewGroupIcon?.value || '👥').trim() || '👥'
  if (!name) {
    showToast('请输入群组名称', true)
    return
  }
  state.draftGroups.push({
    id: `group-${Date.now().toString(36)}`,
    name,
    icon,
    botIds: []
  })
  if (elNewGroupName) elNewGroupName.value = ''
  render()
})

elSaveGroupsBtn?.addEventListener('click', () => {
  void saveDraftGroups()
})

// Card clicks: numbers, jump, collapse, group open. The card BODY does nothing now.
elPanelScroll?.addEventListener('click', (e) => {
  const reviewBtn = e.target.closest('[data-review-card]')
  if (reviewBtn) {
    e.stopPropagation()
    openReviewsModal(reviewBtn.getAttribute('data-card-kind') || 'bot', reviewBtn.getAttribute('data-review-card'))
    return
  }

  const sessionsBtn = e.target.closest('[data-sessions-card]')
  if (sessionsBtn) {
    e.stopPropagation()
    openSessionsModal(sessionsBtn.getAttribute('data-card-kind') || 'bot', sessionsBtn.getAttribute('data-sessions-card'))
    return
  }

  const jumpBtn = e.target.closest('[data-jump-card]')
  if (jumpBtn) {
    e.stopPropagation()
    void jumpToCard(jumpBtn.getAttribute('data-card-kind') || 'bot', jumpBtn.getAttribute('data-jump-card'))
    return
  }

  // A「未关联」card with no worktree id has nowhere to jump: tell the user instead of no-op.
  if (e.target.closest('[data-no-jump]')) {
    e.stopPropagation()
    showToast('无法定位该会话的工作区，请从左侧边栏打开', true)
    return
  }

  // Group header: ONLY the「进群聊 ↗」tag enters the chat. Checked FIRST so the whole-header
  // collapse handler below can never swallow it.
  const enterTag = e.target.closest('.enter-chat-tag[data-open-group]')
  if (enterTag) {
    e.stopPropagation()
    const group = findGroupById(enterTag.getAttribute('data-open-group'))
    if (group) void openGroup(group)
    else showToast('未找到对应的群组，请刷新后重试。', true)
    return
  }

  // Any click on a group header — the caret, the title, the stacked avatars, the preview or the
  // 等你/运行 badges — collapses / expands that group.
  const groupHeader = e.target.closest('.group-header-a, .group-header[data-toggle-group]')
  if (groupHeader) {
    e.stopPropagation()
    const sectionId = groupHeader.closest('.group-block')?.getAttribute('data-group') ||
      groupHeader.getAttribute('data-toggle-group') ||
      groupHeader.querySelector('[data-toggle-group]')?.getAttribute('data-toggle-group')
    if (sectionId) {
      const collapsed = state.collapsed
      collapsed[sectionId] = !collapsed[sectionId]
      persistCollapsed()
      render()
    }
    return
  }

  // Deliberately no jump on the card body: only the「跳转」button opens a workspace.
  const botEl = e.target.closest('[data-open-bot]')
  if (botEl) {
    e.stopPropagation()
  }
})

elChatsDrawer?.addEventListener('click', (e) => {
  if (e.target.closest('[data-close-chats]')) {
    state.expandedChatsBot = null
    state.expandedChats = []
    render()
    return
  }
  const item = e.target.closest('[data-open-chat-id]')
  if (item && state.expandedChatsBot) {
    const chatId = item.getAttribute('data-open-chat-id')
    if (!chatId?.trim()) return showToast('缺少目标会话 ID，请刷新会话列表。', true)
    void openBot(state.expandedChatsBot, chatId)
  }
})

elManagerList?.addEventListener('click', (e) => {
  if (handleGroupClick(e.target)) return
  const delBtn = e.target.closest('[data-mgr-delete]')
  if (delBtn) {
    const gid = delBtn.getAttribute('data-mgr-delete')
    state.draftGroups = state.draftGroups.filter((g) => g.id !== gid)
    render()
    return
  }
  const chip = e.target.closest('[data-mgr-toggle-bot]')
  if (chip) {
    const gid = chip.closest('[data-mgr-group]')?.getAttribute('data-mgr-group')
    toggleDraftMembership(state.draftGroups, gid, chip.getAttribute('data-mgr-toggle-bot'))
    render()
  }
})

elManagerList?.addEventListener('input', (e) => {
  const iconInput = e.target.closest('[data-mgr-icon]')
  if (iconInput) {
    const gid = iconInput.getAttribute('data-mgr-icon')
    const g = state.draftGroups.find((x) => x.id === gid)
    if (g) g.icon = iconInput.value
    return
  }
  const nameInput = e.target.closest('[data-mgr-name]')
  if (nameInput) {
    const gid = nameInput.getAttribute('data-mgr-name')
    const g = state.draftGroups.find((x) => x.id === gid)
    if (g) g.name = nameInput.value
  }
})

// ── Popup bindings ────────────────────────────────────────────────────────────

elModalScrim?.addEventListener('click', closeModal)

elModal?.addEventListener('click', (e) => {
  if (e.target.closest('[data-close-modal]')) {
    closeModal()
    return
  }
  // 审查看板-style card actions: 确认完成 / 去查看 / 回复 / 看全文.
  const markReadBtn = e.target.closest('[data-review-mark-read]')
  if (markReadBtn) {
    void markReviewRead(markReadBtn.getAttribute('data-review-mark-read'))
    return
  }
  const unreadBtn = e.target.closest('[data-review-unread]')
  if (unreadBtn) {
    void unreadReview(unreadBtn.getAttribute('data-review-unread'))
    return
  }
  const filterChip = e.target.closest('[data-allreview-filter]')
  if (filterChip) {
    state.allReviewFilter = filterChip.getAttribute('data-allreview-filter') === 'read' ? 'read' : 'review'
    renderModal()
    return
  }
  const completeBtn = e.target.closest('[data-review-complete]')
  if (completeBtn) {
    void completeReview(completeBtn.getAttribute('data-review-complete'))
    return
  }
  const openBtn = e.target.closest('[data-review-open]')
  if (openBtn) {
    void openSessionFocus(openBtn.getAttribute('data-review-open'))
    return
  }
  const replyToggle = e.target.closest('[data-review-reply-toggle]')
  if (replyToggle) {
    toggleReviewReply(replyToggle.getAttribute('data-review-reply-toggle'))
    return
  }
  const viewBtn = e.target.closest('[data-review-view]')
  if (viewBtn) {
    void toggleReviewDetail(viewBtn.getAttribute('data-review-view'))
    return
  }
  const sessionView = e.target.closest('[data-session-view]')
  if (sessionView) {
    void openSessionDetail(sessionView.getAttribute('data-session-view'))
    return
  }
  // A Bot's own chat-history row in the 会话 popup: open that exact chat (bots.openChat).
  // Only wired when that popup actually listed a Bot's chats (state.sessionsChatBot); a non-Bot
  // card's history rows would otherwise try to open a Bot that does not exist.
  const openChatRow = e.target.closest('[data-open-chat-id]')
  if (openChatRow && state.modal?.mode === 'sessions' && state.sessionsChatBot) {
    const chatId = openChatRow.getAttribute('data-open-chat-id')
    const bot = getAllBotsFromSnapshot(state.snapshot).find((b) => b.name === state.sessionsChatBot)
    if (bot && chatId) void openBot(bot, chatId)
    return
  }
  const replyBtn = e.target.closest('[data-reply-send]')
  if (replyBtn) {
    void sendReply(replyBtn.getAttribute('data-reply-send'))
  }
})

// ⌘↵ inside a reply box sends, matching the 审查看板 reply box.
elModal?.addEventListener('keydown', (e) => {
  if (e.key !== 'Enter' || !(e.metaKey || e.ctrlKey)) return
  const target = e.target
  if (!target || target.id !== 'replyInput') return
  e.preventDefault()
  const sendBtn = elModal.querySelector('[data-reply-send]')
  if (sendBtn) sendReply(sendBtn.getAttribute('data-reply-send'))
})

// Keep the popup header count live when plus updates arrive while it is open.
function refreshReviewButton() {
  if (!elReviewsBtnCount) return
  const total = state.plus?.allReviewCount || 0
  elReviewsBtnCount.textContent = String(total)
  elReviewsBtnCount.classList.toggle('has-items', total > 0)
}

async function init() {
  render()
  if (typeof orca === 'undefined') return

  if (typeof orca.on === 'function') {
    orca.on('theme', ({ colorScheme }) => {
      document.documentElement.dataset.theme = colorScheme
    })
    orca.on('workspace.changed', ({ context }) => {
      focusedWorkspace = context?.workspaceId ?? null
      selectPanelWorkspace(state, focusedWorkspace)
      syncSelection()
    })
  }

  try {
    const savedCollapsed = await orca.storage.get(STORAGE_COLLAPSED_KEY).catch(() => null)
    if (savedCollapsed && typeof savedCollapsed === 'object' && !Array.isArray(savedCollapsed)) {
      state.collapsed = { ...savedCollapsed }
    }
  } catch {
    // Ignore storage read failures.
  }

  // Never open the panel with nothing to see: if every section that actually has members is
  // collapsed, the list looks empty ("Bots disappeared"). Expand them and persist the repair.
  if (state.snapshot && expandAllCollapsedWithMembers()) persistCollapsed()

  if (orca.plugin && typeof orca.plugin.on === 'function') {
    let receivedFloatStatus = false
    orca.plugin.on('bots.floatWindowChanged', (status) => {
      receivedFloatStatus = true
      showFloatStatus(status)
    })
    void orca.plugin.request('bots.floatWindowStatus').then((status) => {
      if (!receivedFloatStatus) showFloatStatus(status)
    }).catch(() => {})

    orca.plugin.on('bots.updated', (snapshot) => {
      acceptSnapshot(snapshot)
      state.loading = false
      if (!state.managerOpen) {
        state.draftGroups = (snapshot.customGroups || []).map((g) => ({ ...g, botIds: [...g.botIds] }))
      }
      render()
      if (hasMissingAvatarAssets(snapshot)) {
        void fetchSnapshot(false)
      }
    })

    // The worker re-broadcasts the merged+ snapshot after every poll / review action.
    orca.plugin.on('plus.updated', (plusSnapshot) => {
      acceptPlus(plusSnapshot)
      if (plusSnapshot?.bots) {
        acceptSnapshot(plusSnapshot.bots)
        state.loading = false
        if (!state.managerOpen) {
          state.draftGroups = (plusSnapshot.bots.customGroups || []).map((g) => ({ ...g, botIds: [...g.botIds] }))
        }
      }
      refreshReviewButton()
      render()
    })
  }

  await fetchSnapshot(false)
}

void init()
