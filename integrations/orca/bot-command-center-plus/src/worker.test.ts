// Worker-level tests: drive the real activate(orca) over a mock host + a fake CLI adapter,
// proving the two card numbers come from the live CLI data and that the RPC wiring is correct.
import { afterEach, assert, mockHost, mountWorker, test } from 'orca/testing'
import type { LiveSession } from './protocol'
import type { OrcaCliAdapter } from './orcaCli'
import * as workerModule from './worker'

afterEach(() => {
  workerModule.__setDepsForTests(null)
})

type FakeCli = OrcaCliAdapter & {
  sentReplies: { id: string; text: string }[]
  focusedBots: { botName: string; sessionId: string }[]
  focusedSessions: string[]
}

function makeCli(sessions: LiveSession[], worktrees: Awaited<ReturnType<OrcaCliAdapter['listWorktrees']>>): FakeCli {
  const sentReplies: { id: string; text: string }[] = []
  const focusedBots: { botName: string; sessionId: string }[] = []
  const focusedSessions: string[] = []
  return {
    sentReplies,
    focusedBots,
    focusedSessions,
    async loadSessions() {
      return { sessions, worktrees }
    },
    async listWorktrees() {
      return worktrees
    },
    async focusSession(s) {
      focusedSessions.push(s.id)
      return { ok: true }
    },
    async focusBotChat(botName, sessionId) {
      focusedBots.push({ botName, sessionId })
      return { ok: true }
    },
    async focusNativeChatTab() {
      return { ok: true, via: 'tab' }
    },
    async sendReply(session, text) {
      sentReplies.push({ id: session.id, text })
      return { ok: true, message: '已发送回复，状态已切回进行中' }
    },
    async readLatestReply() {
      return { ok: true, text: '完整回复正文' }
    }
  }
}

function rawWorktreePs(worktrees: unknown[]) {
  return JSON.stringify({ ok: true, result: { worktrees } })
}

function botListJson(bots: unknown[]) {
  return JSON.stringify({ ok: true, result: { bots } })
}

const BOTS = [
  { id: 'bot1', name: '需求编写', agent: 'pi', paused: false, specialty: '', chats: { count: 2, home: true } }
]

function liveSessions(): LiveSession[] {
  return [
    {
      id: 'home',
      kind: 'chat',
      agent: 'pi',
      rawState: 'done',
      worktreeId: 'folder:1',
      workspace: '需求编写',
      repo: '',
      paneKey: 'p-home',
      title: '需求编写',
      lastAssistantMessage: '已收到',
      updatedAt: 1000,
      botName: '需求编写'
    },
    {
      id: 'chat2',
      kind: 'chat',
      agent: 'pi',
      rawState: 'blocked', // blocked -> review immediately
      worktreeId: 'folder:1',
      workspace: '需求编写',
      repo: '',
      paneKey: 'p-chat2',
      title: '需求评审',
      lastAssistantMessage: '请确认是否采用方案二',
      updatedAt: 2000,
      botName: '需求编写'
    },
    {
      id: 'proj',
      kind: 'chat',
      agent: 'pi',
      rawState: 'blocked', // project worktree session, also blocked -> project review
      worktreeId: 'wtP',
      workspace: 'master',
      repo: 'ai-lubricant',
      paneKey: 'p-proj',
      title: '构建任务',
      lastAssistantMessage: '等待决定',
      updatedAt: 3000
    }
  ]
}

const PROJECT_WORKTREES = [{ worktreeId: 'wtP', repo: 'ai-lubricant', displayName: 'master', workspaceKind: 'git', isArchived: false, agents: [] }]

function installWorker(overrides: Partial<{ runOrcaCli: (a: string[], t?: number) => Promise<string> }> = {}) {
  const cli = makeCli(liveSessions(), PROJECT_WORKTREES)
  const runOrcaCli =
    overrides.runOrcaCli ??
    (async (args: string[]) => {
      if (args[0] === 'bot' && args[1] === 'list') return botListJson(BOTS)
      if (args[0] === 'worktree' && args[1] === 'ps') return rawWorktreePs([])
      if (args[0] === 'bot' && args[1] === 'chats')
        return JSON.stringify({ ok: true, result: { chats: [{ id: 'home', title: 'Home', home: true, closed: false }] } })
      return JSON.stringify({ ok: true, result: {} })
    })
  workerModule.__setDepsForTests({
    cli,
    runOrcaCli,
    readLocalIdentities: async () => [{ id: 'bot1', name: '需求编写' }],
    readLocalBotMeta: async () => ({ byId: new Map(), byName: new Map() }),
    readMascotAssets: async () => new Map(),
    readDbBotGroups: async () => [],
    now: () => 100000,
    enablePolling: false
  })
  return cli
}

function makeHost() {
  return mockHost({
    results: {
      'workspace.readContext': null,
      'workspace.open': { opened: true },
      'agents.list': { agents: [] },
      'statusBar.update': { ok: true }
    }
  })
}

test('plus.snapshot computes 待审数/会话数 for a Bot and a Project from real CLI data', async () => {
  installWorker()
  const host = makeHost()
  const w = await mountWorker(workerModule, { host })
  const snap = await w.request('plus.snapshot', { force: true })

  // Bot「需求编写」owns 2 sessions and 1 pending review (chat2 blocked).
  assert.equal(snap.botStats['需求编写'].sessionCount, 2)
  assert.equal(snap.botStats['需求编写'].reviewCount, 1)
  // Project wtP owns 1 session and 1 pending review.
  assert.equal(snap.projectStats['wtP'].sessionCount, 1)
  assert.equal(snap.projectStats['wtP'].reviewCount, 1)
  // The「所有待审」total is the union of pending reviews (chat2 + proj).
  assert.equal(snap.allReviewCount, 2)
  // Projects come only from the ordinary git worktree.
  assert.equal(snap.projectGroups.length, 1)
  assert.equal(snap.projectGroups[0].repo, 'ai-lubricant')
  // Session popup rows for the Bot exist and are grouped by owner.
  assert.equal(snap.sessionsByOwner['bot:需求编写'].length, 2)
  assert.equal(snap.sessionsByOwner['project:wtP'].length, 1)
  await w.deactivate()
})

test('plus.card.reply sends via CLI and flips the card to working', async () => {
  const cli = installWorker()
  const host = makeHost()
  const w = await mountWorker(workerModule, { host })
  await w.request('plus.snapshot', { force: true })

  const res = await w.request('plus.card.reply', { id: 'home', text: '继续' })
  assert.equal(res.ok, true)
  assert.deepEqual(cli.sentReplies, [{ id: 'home', text: '继续' }])
  assert.ok(res.snapshot)
  // The replied session is now working, so it is not in the pending-review set.
  const homeCard = res.snapshot!.reviewCards.find((c) => c.id === 'home')
  assert.equal(homeCard?.bucket, 'working')
  await w.deactivate()
})

test('plus.card.complete refuses a card that is waiting for a human decision', async () => {
  installWorker()
  const host = makeHost()
  const w = await mountWorker(workerModule, { host })
  await w.request('plus.snapshot', { force: true })
  const res = await w.request('plus.card.complete', { id: 'chat2' })
  assert.equal(res.ok, false)
  assert.match(res.message || '', /拍板|回复/)
  await w.deactivate()
})

test('plus.card.markRead moves a pending card to 已阅; plus.card.unread moves it back', async () => {
  installWorker()
  const host = makeHost()
  const w = await mountWorker(workerModule, { host })
  await w.request('plus.snapshot', { force: true })

  const marked = await w.request('plus.card.markRead', { id: 'chat2' })
  assert.equal(marked.ok, true)
  assert.ok(marked.snapshot)
  const readCard = marked.snapshot!.reviewCards.find((c) => c.id === 'chat2')
  assert.equal(readCard?.bucket, 'read')
  // A 已阅 card is no longer counted as pending review.
  assert.equal(marked.snapshot!.allReviewCount, 1)

  const back = await w.request('plus.card.unread', { id: 'chat2' })
  assert.equal(back.ok, true)
  const reviewCard = back.snapshot!.reviewCards.find((c) => c.id === 'chat2')
  assert.equal(reviewCard?.bucket, 'review')
  assert.equal(back.snapshot!.allReviewCount, 2)
  await w.deactivate()
})

test('plus.jump(bot) focuses the bot home chat via CLI; cc.jump(project) opens the workspace', async () => {
  const cli = installWorker()
  const host = makeHost()
  const w = await mountWorker(workerModule, { host })
  await w.request('plus.snapshot', { force: true })

  const botJump = await w.request('plus.jump', { kind: 'bot', id: '需求编写' })
  assert.equal(botJump.ok, true)
  assert.equal(cli.focusedBots.length, 1)
  assert.equal(cli.focusedBots[0].botName, '需求编写')
  assert.equal(cli.focusedBots[0].sessionId, 'home')

  const projJump = await w.request('plus.jump', { kind: 'project', id: 'wtP', workspaceId: 'wtP' })
  assert.equal(projJump.ok, true)
  const opens = host.callsOf('workspace.open') as { workspaceId: string }[]
  assert.ok(opens.some((c) => c.workspaceId === 'wtP'))
  await w.deactivate()
})

test('plus.card.open focuses the exact session; cc.card.detail reads the full reply', async () => {
  const cli = installWorker()
  const host = makeHost()
  const w = await mountWorker(workerModule, { host })
  await w.request('plus.snapshot', { force: true })

  const open = await w.request('plus.card.open', { id: 'proj' })
  assert.equal(open.ok, true)
  assert.deepEqual(cli.focusedSessions, ['proj'])

  const detail = await w.request('plus.card.detail', { id: 'chat2' })
  assert.equal(detail.ok, true)
  assert.equal(detail.text, '完整回复正文')
  await w.deactivate()
})

// ── The ORIGINAL「Bot 指挥台」RPC surface must keep working for the copied HTML panel ──

test('bots.snapshot still answers the original BotsSnapshot (groups / soloBots / hosts)', async () => {
  installWorker()
  const host = makeHost()
  const w = await mountWorker(workerModule, { host })
  const snapshot = await w.request('bots.snapshot', { force: true })
  assert.ok(Array.isArray(snapshot.groups))
  assert.ok(Array.isArray(snapshot.soloBots))
  assert.ok(Array.isArray(snapshot.hosts))
  assert.equal(snapshot.counts.all, 1)
  // The roster keeps the original Bot fields the HTML panel renders (avatar/status/chats).
  const only = snapshot.soloBots[0] ?? snapshot.groups.flatMap((g) => g.bots)[0]
  assert.equal(only.name, '需求编写')
  assert.ok('avatarColor' in only)
  assert.ok('status' in only)
  assert.ok('chatsCount' in only)
  await w.deactivate()
})

test('bots.listChats / bots.openChat still answer for the copied panel', async () => {
  installWorker()
  const host = makeHost()
  const w = await mountWorker(workerModule, { host })
  await w.request('bots.snapshot', { force: true })

  const chats = await w.request('bots.listChats', { botName: '需求编写' })
  assert.equal(chats.ok, true)
  assert.equal(chats.chats.length, 1)

  const opened = await w.request('bots.openChat', { targetType: 'chat', botName: '需求编写', chatId: 'home' })
  assert.equal(opened.ok, true)
  await w.deactivate()
})

test('bots.saveCustomGroups persists normalized groups and returns a fresh snapshot', async () => {
  installWorker()
  const host = makeHost()
  const w = await mountWorker(workerModule, { host })
  await w.request('bots.snapshot', { force: true })
  const res = await w.request('bots.saveCustomGroups', {
    groups: [{ id: 'g1', name: '我的分组', icon: '👥', botIds: ['需求编写'] }]
  })
  assert.equal(res.ok, true)
  assert.equal(res.snapshot.customGroups.length, 1)
  assert.equal(res.snapshot.customGroups[0].name, '我的分组')
  await w.deactivate()
})

test('plus.updated carries the bots half so the HTML panel can render from one push', async () => {
  installWorker()
  const host = makeHost()
  const w = await mountWorker(workerModule, { host })
  await w.request('plus.snapshot', { force: true })
  const updated = w.posts.filter((p) => p.event === 'plus.updated')
  assert.ok(updated.length > 0, 'plus.updated was posted')
  const payload = updated[updated.length - 1].payload as { bots?: { counts?: { all?: number } }; allReviewCount?: number }
  assert.ok(payload?.bots, 'payload carries bots')
  assert.equal(payload.bots?.counts?.all, 1)
  assert.equal(payload.allReviewCount, 2)
  await w.deactivate()
})
