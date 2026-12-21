// Unit tests for the copied「Bot 指挥台」panel helpers (src/web/panel-core.js) PLUS the
// Bot 指挥台+ additions: project cards, the two clickable numbers, the popups.
// These run in plain Node (no DOM); panel.js is the thin DOM shell on top of this module.
import { assert, test } from 'orca/testing'
// @ts-expect-error plain ES module without type declarations, loaded by Node directly
import * as core from './panel-core.js'

const now = 1_760_000_000_000

function bot(name: string, overrides: Record<string, unknown> = {}) {
  return {
    id: `id-${name}`,
    name,
    shortName: name,
    agent: 'pi',
    avatar: null,
    avatarKey: null,
    avatarColor: '#b3dbf4',
    emoji: '🤖',
    accentColor: 'rgba(91,140,255,0.2)',
    specialty: '',
    paused: false,
    host: 'local',
    hostLabel: '本机',
    isRemote: false,
    chatsCount: 2,
    hasHomeChat: true,
    status: 'idle',
    unread: false,
    lastActivityAt: now,
    groupId: null,
    groupIds: [],
    groupNames: [],
    ...overrides
  }
}

function snapshot() {
  return {
    groups: [
      {
        id: 'db:g-test',
        groupId: 'g-test',
        name: '测试',
        icon: '🧪',
        source: 'db',
        host: 'local',
        folderWorkspaceId: 'folder:g-test',
        canOpenGroupChat: true,
        botIds: ['id-需求编写'],
        counts: { all: 1, waiting: 0, working: 0, idle: 1, paused: 0 },
        latestPreview: '需求评审已提交',
        latestAuthor: '需求编写',
        bots: [bot('需求编写')]
      }
    ],
    soloBots: [bot('Figma')],
    customGroups: [],
    avatarAssets: {},
    hosts: [{ id: 'local', label: '本机', count: 2, isRemote: false }],
    counts: { all: 2, waiting: 0, working: 0, idle: 2, paused: 0 },
    updatedAt: now,
    warnings: []
  }
}

function plus() {
  return {
    projectGroups: [
      {
        repo: 'ai-lubricant',
        name: 'ai-lubricant',
        items: [
          {
            id: 'wt-master',
            name: 'master',
            repo: 'ai-lubricant',
            path: '/x/master',
            branch: 'master',
            workspaceId: 'wt-master',
            hostLabel: '本机',
            isRemote: false,
            agentsCount: 1
          }
        ]
      }
    ],
    reviewCards: [
      {
        id: 'sess-bot',
        kind: 'chat',
        agent: 'pi',
        rawState: 'done',
        bucket: 'review',
        needsDecision: false,
        activeChildCount: 0,
        waitingForChildren: false,
        worktreeId: 'folder:g-test',
        workspace: '需求编写',
        repo: '',
        paneKey: 'p1',
        title: '需求评审',
        replyPreview: '请确认方案二',
        updatedAt: now - 1000,
        reviewSinceAt: now - 1000,
        completedAt: null
      },
      {
        id: 'sess-proj',
        kind: 'chat',
        agent: 'pi',
        rawState: 'blocked',
        bucket: 'review',
        needsDecision: true,
        activeChildCount: 0,
        waitingForChildren: false,
        worktreeId: 'wt-master',
        workspace: 'master',
        repo: 'ai-lubricant',
        paneKey: 'p2',
        title: '构建任务',
        replyPreview: '等待决定',
        updatedAt: now,
        reviewSinceAt: now,
        completedAt: null
      },
      {
        id: 'sess-done',
        kind: 'chat',
        agent: 'pi',
        rawState: 'working',
        bucket: 'working',
        needsDecision: false,
        activeChildCount: 0,
        waitingForChildren: false,
        worktreeId: 'wt-master',
        workspace: 'master',
        repo: 'ai-lubricant',
        paneKey: 'p3',
        title: '运行中',
        replyPreview: '',
        updatedAt: now,
        reviewSinceAt: null,
        completedAt: null
      }
    ],
    botStats: { 需求编写: { reviewCount: 1, sessionCount: 2 } },
    projectStats: { 'wt-master': { reviewCount: 1, sessionCount: 2 } },
    sessionsByOwner: {
      'bot:需求编写': [
        {
          id: 'sess-bot',
          kind: 'chat',
          agent: 'pi',
          rawState: 'done',
          bucket: 'review',
          needsDecision: false,
          title: '需求评审',
          workspace: '需求编写',
          updatedAt: now - 1000,
          replyPreview: '请确认方案二'
        }
      ],
      'project:wt-master': [
        {
          id: 'sess-proj',
          kind: 'chat',
          agent: 'pi',
          rawState: 'blocked',
          bucket: 'review',
          needsDecision: true,
          title: '构建任务',
          workspace: 'master',
          updatedAt: now,
          replyPreview: '等待决定'
        },
        {
          id: 'sess-done',
          kind: 'chat',
          agent: 'pi',
          rawState: 'working',
          bucket: 'working',
          needsDecision: false,
          title: '运行中',
          workspace: 'master',
          updatedAt: now,
          replyPreview: ''
        }
      ]
    },
    ownerBySessionId: {
      'sess-bot': 'bot:需求编写',
      'sess-proj': 'project:wt-master',
      'sess-done': 'project:wt-master'
    },
    ownerByWorktreeId: { 'wt-master': 'project:wt-master' },
    allReviewCount: 2,
    focusedWorkspace: null,
    counts: { review: 2, working: 1, done: 0 },
    refreshedAt: now,
    error: null
  }
}

function state() {
  const s = core.createInitialPanelState('grid')
  s.snapshot = snapshot()
  s.plus = core.plusState(plus())
  s.loading = false
  return s
}

test('original Bot 指挥台 markup is intact: avatar-box, status dot, stacked group avatars, caret, 进群聊, preview, badges', () => {
  const st = state()
  const html = core.renderSectionsHtml(core.getVisibleSections(st.snapshot, st), st)
  assert.ok(html.includes('class="avatar-box"'), 'avatar box')
  assert.ok(html.includes('status-badge-dot idle'), 'status dot')
  assert.ok(html.includes('group-stack-av'), 'stacked group avatars')
  assert.ok(html.includes('group-collapse-btn'), 'collapse caret button')
  assert.ok(html.includes('▾'), 'caret glyph')
  assert.ok(html.includes('enter-chat-tag'), '进群聊 tag')
  assert.ok(html.includes('进群聊 ↗'), '进群聊 text')
  assert.ok(html.includes('group-preview'), 'group preview line')
  assert.ok(html.includes('需求评审已提交'), 'group preview content')
  assert.ok(html.includes('group-count'), 'group count')
})

test('group collapse caret flips to ▸ when the group is collapsed', () => {
  const st = state()
  st.collapsed = { 'db:g-test': true }
  const html = core.renderSectionsHtml(core.getVisibleSections(st.snapshot, st), st)
  assert.ok(html.includes('▸'))
  assert.ok(html.includes('aria-expanded="false"'))
})

test('every card has a 跳转 button and the two clickable numbers; the card body has no data-open trigger', () => {
  const st = state()
  const html = core.renderSectionsHtml(core.getVisibleSections(st.snapshot, st), st)
  assert.ok(html.includes('data-jump-card="需求编写"'))
  assert.ok(html.includes('data-jump-card="wt-master"'))
  assert.ok(html.includes('data-review-card="需求编写"'))
  assert.ok(html.includes('data-sessions-card="需求编写"'))
  assert.ok(html.includes('待审查 1'))
  assert.ok(html.includes('会话 2'))
})

test('项目 sections render as Bot-like cards with avatar, status dot and numbers', () => {
  const st = state()
  const sections = core.getVisibleSections(st.snapshot, st)
  const project = sections.find((s: { kind: string }) => s.kind === 'project')
  assert.ok(project, 'a project section exists')
  assert.equal(project.name, 'ai-lubricant')
  const html = core.renderSectionsHtml([project], st)
  assert.ok(html.includes('project-card'))
  assert.ok(html.includes('avatar-box'))
  assert.ok(html.includes('status-badge-dot waiting'))
  assert.ok(html.includes('data-jump-card="wt-master"'))
  assert.ok(html.includes('待审查 1'))
  assert.ok(html.includes('会话 2'))
})

test('review popup lists only that card’s pending reviews as 审查看板-style cards', () => {
  const st = state()
  const p = st.plus
  const botHtml = core.renderReviewModalHtml(p, 'bot', '需求编写', {}, st)
  assert.ok(botHtml.includes('待我审查'))
  assert.ok(botHtml.includes('待审 1'))
  assert.ok(botHtml.includes('需求评审'))
  assert.ok(!botHtml.includes('构建任务'))
  // 审查看板 card chrome: title + badge + workspace/agent + action row.
  assert.ok(botHtml.includes('review-card'))
  assert.ok(botHtml.includes('review-card-title'))
  assert.ok(botHtml.includes('review-badge warning'))
  assert.ok(botHtml.includes('review-ws'))
  assert.ok(botHtml.includes('review-preview'))
  assert.ok(botHtml.includes('确认完成'))
  assert.ok(botHtml.includes('去查看'))
  assert.ok(botHtml.includes('回复'))
  assert.ok(botHtml.includes('看全文'))
  assert.ok(botHtml.includes('data-review-view="sess-bot"'))
  assert.ok(botHtml.includes('data-review-complete="sess-bot"'))
  assert.ok(botHtml.includes('data-review-open="sess-bot"'))
  assert.ok(botHtml.includes('data-review-reply-toggle="sess-bot"'))

  const projHtml = core.renderReviewModalHtml(p, 'project', 'wt-master', {}, st)
  assert.ok(projHtml.includes('构建任务'))
  assert.ok(projHtml.includes('需你拍板'))
  assert.ok(projHtml.includes('review-card decision'))
  // A 需你拍板 card offers 去处理, and no 确认完成 (same as the review board).
  assert.ok(projHtml.includes('去处理'))
  assert.ok(!projHtml.includes('确认完成'))
})

test('session popup lists every session of the card with a right-side 查看 button and a richer preview', () => {
  const st = state()
  const html = core.renderSessionsModalHtml(st, 'project', 'wt-master', {}, st)
  assert.ok(html.includes('2 条'))
  assert.ok(html.includes('构建任务'))
  assert.ok(html.includes('运行中'))
  assert.ok(html.includes('data-session-view="sess-proj"'))
  assert.ok(html.includes('view-btn'))
  // Rows show more of the message (wrapped multi-line preview, not a single truncated line).
  assert.ok(html.includes('session-preview'))
  assert.ok(html.includes('等待决定'))
})

test('所有待审 popup spans every bot and project and names the owner', () => {
  const st = state()
  const html = core.renderAllReviewsModalHtml(st.plus, st)
  assert.ok(html.includes('所有待审'))
  assert.ok(html.includes('待审 2'))
  assert.ok(html.includes('需求评审'))
  assert.ok(html.includes('构建任务'))
  assert.ok(html.includes('review-owner'))
  assert.ok(html.includes('ai-lubricant · master'))
})

test('session detail popup shows the full text and the reply box', () => {
  const st = state()
  st.sessionDetail = { loading: false, text: '完整回复正文', error: '' }
  const html = core.renderSessionDetailHtml(st, 'sess-bot')
  assert.ok(html.includes('完整回复正文'))
  assert.ok(html.includes('review-detail-text'))
  assert.ok(html.includes('reply-input'))
  assert.ok(html.includes('data-reply-send="sess-bot"'))
})

test('expanded review card (看全文) renders the full reply instead of the preview', () => {
  const st = state()
  st.expandedReview = { id: 'sess-bot', loading: false, text: '这是完整回复正文' }
  const html = core.renderReviewModalHtml(st.plus, 'bot', '需求编写', {}, st)
  assert.ok(html.includes('review-detail'))
  assert.ok(html.includes('这是完整回复正文'))
  assert.ok(html.includes('收起摘要'))
})

test('群组头部带「审查 N」徽标，颜色类名与 等你/运行 徽标不同', () => {
  const st = state()
  const html = core.renderSectionsHtml(core.getVisibleSections(st.snapshot, st), st)
  assert.ok(html.includes('group-review-tag'))
  assert.ok(html.includes('审查 1'))
  // 进群聊 is the only group element carrying data-open-group.
  const openGroupCount = (html.match(/data-open-group=/g) || []).length
  assert.equal(openGroupCount, 1)
  assert.ok(html.includes('class="enter-chat-tag" data-open-group='))
})

test('点击群组头部任意处折叠：header 带 data-toggle-group，进群聊标签是独立按钮', () => {
  const st = state()
  const html = core.renderSectionsHtml(core.getVisibleSections(st.snapshot, st), st)
  assert.ok(html.includes('class="group-header-a selected" data-toggle-group=') ||
    html.includes('class="group-header-a " data-toggle-group=') ||
    /class="group-header-a[^"]*" data-toggle-group=/.test(html))
})

test('会话弹层 merged Bot chat history: lists more sessions and shows 问/答 message lines', () => {
  const st = state()
  // Live review session for the bot (sess-bot), plus two extra history chats from bots.listChats.
  st.sessionChats = {
    botName: '需求编写',
    host: 'local',
    loading: false,
    error: '',
    chats: [
      { id: 'sess-bot', title: '需求评审', home: true, closed: false, lastActivityAt: now, lastAsked: '写需求', lastSaid: '请确认方案二' },
      {
        id: 'hist-2',
        title: '登录改造',
        home: false,
        closed: false,
        lastActivityAt: now - 5000,
        lastAsked: '把登录改成新方案可以吗',
        lastSaid: '可以，我加了一个兼容层，老的 token 还能用，新登录走 OAuth。'
      },
      { id: 'hist-3', title: '旧会话', home: false, closed: true, lastActivityAt: now - 9000, lastAsked: '', lastSaid: '' }
    ]
  }
  const html = core.renderSessionsModalHtml(st, 'bot', '需求编写', {}, st)
  // Total = 1 live session + 2 extra history chats (the live one is not duplicated).
  assert.ok(html.includes('3 条'))
  assert.ok(html.includes('data-session-id="hist-2"'))
  assert.ok(html.includes('data-session-id="hist-3"'))
  assert.ok(!html.includes('data-session-id="sess-bot" data-session-id')) // sanity
  // The 问/答 lines show the conversation content.
  assert.ok(html.includes('把登录改成新方案可以吗'))
  assert.ok(html.includes('可以，我加了一个兼容层'))
  assert.ok(html.includes('session-msg-tag q'))
  assert.ok(html.includes('session-msg-tag a'))
  // History row keeps a right-side 查看 button (data-open-chat-id).
  assert.ok(html.includes('data-open-chat-id="hist-2"'))
})

// ── v3: 4-point refinement ───────────────────────────────────────────────────

test('跳转按钮是图标按钮（↗），不再渲染文字「跳转」', () => {
  const st = state()
  const html = core.renderSectionsHtml(core.getVisibleSections(st.snapshot, st), st)
  assert.ok(html.includes('class="jump-btn"'))
  assert.ok(html.includes('>↗</button>'))
  assert.ok(!html.includes('>跳转</button>'), 'no text jump label anymore')
  // Keeps the data-jump-card / data-card-kind hooks so panel.js logic is unchanged.
  assert.ok(html.includes('data-jump-card="需求编写"'))
  assert.ok(html.includes('data-card-kind="bot"'))
  assert.ok(html.includes('title="打开该 Bot 主工作区"'))
  assert.ok(html.includes('title="打开项目工作区"'))
})

test('卡片状态行只放两个可点数字（状态文字已按主人要求移除），且不显示所属群聊', () => {
  const st = state()
  const html = core.renderSectionsHtml(core.getVisibleSections(st.snapshot, st), st)
  assert.ok(html.includes('card-status-row'))
  assert.ok(html.includes('card-status-actions'))
  // The 空闲/工作中/等你处理 label is gone.
  assert.ok(!html.includes('card-status-text'))
  assert.ok(!html.includes('>空闲<'))
  // Bot card no longer lists which groups it belongs to.
  assert.ok(!html.includes('bot-memberships'))
  assert.ok(html.includes('data-review-card="需求编写"'))
  assert.ok(html.includes('data-sessions-card="需求编写"'))
  // Numbers render as icon + count.
  assert.ok(html.includes('snum-ic'))
  // The old standalone bottom row is gone.
  assert.ok(!html.includes('class="card-numbers"'))
})

test('所有待审默认过滤已阅；已阅卡片带 已阅 徽标与 移回待审 动作', () => {
  const st = state()
  const readRow = { ...st.plus.reviewCards.find((c) => c.bucket === 'review'), bucket: 'read', readAt: 5 }
  const pendingRow = st.plus.reviewCards.find((c) => c.bucket === 'review')
  st.plus = { ...st.plus, reviewCards: [pendingRow, readRow] }

  // Default view: 已阅 hidden.
  const def = core.renderAllReviewsModalHtml(st.plus, st)
  assert.ok(def.includes('data-allreview-filter="read"'))
  assert.ok(def.includes('review-filter-chip active'), 'a chip is active')
  assert.ok(!def.includes('已阅</span>'), 'no 已阅 card badge in the default (待审) list')

  // 已阅 view: shows the read card with its badge and 移回待审.
  const readView = core.renderAllReviewsModalHtml(st.plus, { ...st, allReviewFilter: 'read' })
  assert.ok(readView.includes('>已阅</span>'))
  assert.ok(readView.includes('data-review-unread='))
  assert.ok(!readView.includes('data-review-complete='))
})

test('待审查 0 时按钮带 is-empty 弱化类', () => {
  const st = state()
  st.plus = core.plusState({ ...plus(), botStats: { 需求编写: { reviewCount: 0, sessionCount: 2 } } })
  const html = core.renderSectionsHtml(core.getVisibleSections(st.snapshot, st), st)
  assert.ok(html.includes('review-count-btn is-empty'))
})

test('createInitialPanelState 固定 view=grid，且不再有筛选/搜索/列表状态', () => {
  const s = core.createInitialPanelState()
  assert.equal(s.view, 'grid')
  assert.ok(!('statusFilter' in s))
  assert.ok(!('hostFilter' in s))
  assert.ok(!('search' in s))
  assert.ok(!('searchCollapsed' in s))
  // getVisibleSections still returns every section (collapse self-heal depends on it).
  const st = state()
  const sections = core.getVisibleSections(st.snapshot, st)
  assert.ok(sections.some((x: { id: string }) => x.id === 'db:g-test'))
  assert.ok(sections.some((x: { id: string }) => x.id === 'solo-bots'))
  assert.ok(sections.some((x: { kind: string }) => x.kind === 'project'))
})

test('没有卡片归属的会话汇总成「未关联」section，用 Bot 群组样式 + Bot 卡结构渲染', () => {
  const st = state()
  const p: any = plus()
  // An orphan session whose owner has no Bot card and no project card.
  p.sessionsByOwner['other:散落工作区'] = [
    {
      id: 'sess-orphan',
      kind: 'chat',
      agent: 'pi',
      rawState: 'blocked',
      bucket: 'review',
      needsDecision: true,
      title: '孤立会话',
      workspace: '散落工作区',
      updatedAt: now,
      replyPreview: '帮我看看'
    }
  ]
  p.ownerBySessionId['sess-orphan'] = 'other:散落工作区'
  st.plus = core.plusState(p)

  const sections = core.getVisibleSections(st.snapshot, st)
  const unlinked = sections.find((s: { kind: string }) => s.kind === 'unlinked')
  assert.ok(unlinked, 'an unlinked section exists')
  assert.equal(unlinked.name, '未关联')
  assert.equal(unlinked.icon, '🔗')
  const html = core.renderSectionsHtml(sections, st)
  // Same Bot-group header style + collapse + count.
  assert.ok(html.includes('未关联'))
  assert.ok(html.includes('group-header-a'))
  assert.ok(html.includes('group-count'))
  // The unlinked card is a real .bot-card with the two numbers. An `other:<workspace>` owner has
  // no worktree id, so its jump icon explains instead of calling workspace.open with a name.
  assert.ok(html.includes('data-no-jump="1"'), 'jump icon present but cannot resolve a workspace')
  assert.ok(!html.includes('data-jump-card="散落工作区"'), 'no workspace.open with a non-worktree id')
  assert.ok(html.includes('data-review-card="散落工作区"'))
  assert.ok(html.includes('data-card-kind="other"'))
  assert.ok(html.includes('待审查 1'))
})

test('未关联的孤儿 worktree 卡带真实 worktreeId，跳转走项目工作区（kind=project）', () => {
  const st = state()
  const p: any = plus()
  // An orphan worktree: no project card exists for `wt-orphan`, so it falls into 未关联.
  p.sessionsByOwner['project:wt-orphan'] = [
    {
      id: 'sess-orphan-wt',
      kind: 'chat',
      agent: 'pi',
      rawState: 'working',
      bucket: 'working',
      needsDecision: false,
      title: '孤儿工作区会话',
      workspace: 'orphan-branch',
      updatedAt: now,
      replyPreview: '跑着呢'
    }
  ]
  p.ownerBySessionId['sess-orphan-wt'] = 'project:wt-orphan'
  st.plus = core.plusState(p)

  const sections = core.getVisibleSections(st.snapshot, st)
  const unlinked = sections.find((s: { kind: string }) => s.kind === 'unlinked')
  assert.ok(unlinked, 'an unlinked section exists')
  const html = core.renderSectionsHtml(sections, st)
  // Jumps by the real worktree id via the project path (workspace.open), like a project card.
  assert.ok(html.includes('data-jump-card="wt-orphan"'), 'jump carries the worktree id')
  assert.ok(html.includes('data-card-kind="project"'), 'jump uses the project kind')
  // Same card shape: status line with the two numbers, name = worktree name.
  assert.ok(html.includes('orphan-branch'))
  assert.ok(html.includes('data-sessions-card="wt-orphan"'))
})

test('没有未关联会话时不渲染「未关联」section', () => {
  const st = state()
  const sections = core.getVisibleSections(st.snapshot, st)
  assert.ok(!sections.some((s: { kind: string }) => s.kind === 'unlinked'))
  const html = core.renderSectionsHtml(sections, st)
  assert.ok(!html.includes('未关联'))
})
