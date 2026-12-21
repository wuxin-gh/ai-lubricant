// Unit tests for src/aggregate.ts — the pure Bot/Project/Session aggregation.
import { assert, test } from 'orca/testing'
import type { LiveSession, ReviewCard, ProjectGroup } from './protocol'
import {
  buildOwnerStats,
  buildProjectGroups,
  buildSessionsByOwner,
  computeOwnerMaps,
  countReviewCards,
  emptyStats,
  ownerStatusLabel,
  statsForBot,
  statsForProject
} from './aggregate'
import type { RawPsWorktree } from './orcaCli'

function wt(over: Partial<RawPsWorktree>): RawPsWorktree {
  return { repo: 'ai-lubricant', workspaceKind: 'git', isArchived: false, agents: [], ...over }
}

function session(over: Partial<LiveSession>): LiveSession {
  return {
    id: 's',
    kind: 'chat',
    agent: 'pi',
    rawState: 'done',
    worktreeId: '',
    workspace: 'ws',
    repo: '',
    paneKey: '',
    title: 'title',
    lastAssistantMessage: '',
    updatedAt: 0,
    ...over
  }
}

function card(over: Partial<ReviewCard>): ReviewCard {
  return {
    id: 'c',
    kind: 'chat',
    agent: 'pi',
    rawState: 'done',
    bucket: 'review',
    needsDecision: false,
    activeChildCount: 0,
    waitingForChildren: false,
    worktreeId: '',
    workspace: 'ws',
    repo: '',
    paneKey: '',
    title: 'title',
    replyPreview: '',
    updatedAt: 0,
    reviewSinceAt: 0,
    completedAt: null,
    ...over
  }
}

test('projects = ordinary git worktrees with repo !== Bots, grouped by repo, folder/Bots/archived excluded', () => {
  const worktrees: RawPsWorktree[] = [
    wt({ worktreeId: 'wtA1', repo: 'ai-lubricant', displayName: 'master', path: '/x/master' }),
    wt({ worktreeId: 'wtA2', repo: 'ai-lubricant', displayName: 'bot-center-plus', branch: 'bot-center-plus' }),
    wt({ worktreeId: 'wtW', repo: 'work', displayName: 'work' }),
    // excluded:
    wt({ worktreeId: 'folder:1', repo: 'Bots', workspaceKind: 'folder-workspace', botHome: true, displayName: '需求编写' }),
    wt({ worktreeId: 'folder:2', repo: 'Bots', workspaceKind: 'folder-workspace', displayName: '测试' }),
    wt({ worktreeId: 'wtArch', repo: 'old', isArchived: true })
  ]
  const groups = buildProjectGroups(worktrees)
  const repos = groups.map((g) => g.repo).sort()
  assert.deepEqual(repos, ['ai-lubricant', 'work'])
  const al = groups.find((g) => g.repo === 'ai-lubricant')!
  assert.equal(al.items.length, 2)
  assert.deepEqual(al.items.map((i) => i.name).sort(), ['bot-center-plus', 'master'])
  assert.equal(al.items.find((i) => i.name === 'master')!.branch, null)
  assert.equal(al.items.find((i) => i.name === 'bot-center-plus')!.branch, 'bot-center-plus')
})

test('owner maps route bot sessions to bot:<name>, project worktrees to project:<wtId>, orphans still visible', () => {
  const projectGroups: ProjectGroup[] = [
    { repo: 'ai-lubricant', name: 'ai-lubricant', items: [
      { id: 'wtA1', name: 'master', repo: 'ai-lubricant', path: '', branch: null, workspaceId: 'wtA1', hostLabel: '本机', isRemote: false, agentsCount: 3 }
    ] }
  ]
  const sessions = [
    session({ id: 'botSess', botName: '需求编写', worktreeId: 'folder:1' }),
    session({ id: 'projSess', botName: undefined, worktreeId: 'wtA1' }),
    // A Bot can create a child git worktree that still carries its name in `bot`; project wins.
    session({ id: 'projBotField', botName: 'Orca 插件开发', worktreeId: 'wtA1' }),
    session({ id: 'orphan', botName: undefined, worktreeId: 'wt-untracked' }),
    session({ id: 'noWt', botName: undefined, worktreeId: '', workspace: '孤立' })
  ]
  const maps = computeOwnerMaps(sessions, projectGroups)
  assert.equal(maps.ownerBySessionId['botSess'], 'bot:需求编写')
  assert.equal(maps.ownerBySessionId['projSess'], 'project:wtA1')
  assert.equal(maps.ownerBySessionId['projBotField'], 'project:wtA1')
  assert.equal(maps.ownerBySessionId['orphan'], 'project:wt-untracked')
  assert.equal(maps.ownerBySessionId['noWt'], 'other:孤立')
})

test('owner stats: reviewCount only counts review-bucket cards; sessionCount counts every session', () => {
  const projectGroups: ProjectGroup[] = [
    { repo: 'r', name: 'r', items: [
      { id: 'wtP', name: 'p', repo: 'r', path: '', branch: null, workspaceId: 'wtP', hostLabel: '本机', isRemote: false, agentsCount: 1 }
    ] }
  ]
  const sessions = [
    session({ id: 'b1', botName: 'A', worktreeId: 'folder:1' }),
    session({ id: 'b2', botName: 'A', worktreeId: 'folder:1' }),
    session({ id: 'p1', worktreeId: 'wtP' })
  ]
  const reviewCards = [
    card({ id: 'b1', bucket: 'review' }),
    card({ id: 'b2', bucket: 'working' }), // NOT a pending review
    card({ id: 'p1', bucket: 'review' })
  ]
  const maps = computeOwnerMaps(sessions, projectGroups)
  const stats = buildOwnerStats(sessions, reviewCards, maps)
  assert.deepEqual(statsForBot(stats, 'A'), { reviewCount: 1, sessionCount: 2 })
  assert.deepEqual(statsForProject(stats, 'wtP'), { reviewCount: 1, sessionCount: 1 })
  assert.deepEqual(statsForProject(stats, 'missing'), emptyStats())
})

test('the two card numbers are computed from real data: review count + full session count', () => {
  // Mirrors the real shape: one bot with a 3-session Home plus one pending review.
  const projectGroups: ProjectGroup[] = []
  const sessions = [
    session({ id: 'home', botName: '需求编写' }),
    session({ id: 'chat2', botName: '需求编写' }),
    session({ id: 'chat3', botName: '需求编写' })
  ]
  const reviewCards = [card({ id: 'chat2', bucket: 'review' })]
  const maps = computeOwnerMaps(sessions, projectGroups)
  const stats = buildOwnerStats(sessions, reviewCards, maps)
  const s = statsForBot(stats, '需求编写')
  assert.equal(s.sessionCount, 3)
  assert.equal(s.reviewCount, 1)
  // And the「所有待审」total reflects only review-bucket cards.
  assert.equal(countReviewCards(reviewCards), 1)
})

test('sessionsByOwner groups and sorts newest-first, maps to session list rows', () => {
  const projectGroups: ProjectGroup[] = []
  const sessions = [session({ id: 'x', botName: 'B' })]
  const reviewCards = [
    card({ id: 'x', bucket: 'review', updatedAt: 100, title: 'old' }),
    card({ id: 'y', bucket: 'working', updatedAt: 200, title: 'new' })
  ]
  // y belongs to the same bot by owner map (both bot:B) — construct sessions so both map.
  const sessions2 = [session({ id: 'x', botName: 'B' }), session({ id: 'y', botName: 'B' })]
  const maps = computeOwnerMaps(sessions2, projectGroups)
  const grouped = buildSessionsByOwner(reviewCards, maps)
  assert.equal(grouped['bot:B'].length, 2)
  assert.equal(grouped['bot:B'][0].id, 'y') // newest first
  assert.equal(grouped['bot:B'][0].bucket, 'working')
})

test('ownerStatusLabel reflects pending review first, then activity, then idle', () => {
  assert.equal(ownerStatusLabel({ reviewCount: 1, sessionCount: 0 }, []), '待审查')
  assert.equal(ownerStatusLabel({ reviewCount: 0, sessionCount: 1 }, ['working']), '进行中')
  assert.equal(ownerStatusLabel({ reviewCount: 0, sessionCount: 1 }, ['blocked']), '进行中')
  assert.equal(ownerStatusLabel({ reviewCount: 0, sessionCount: 1 }, ['done']), '空闲')
  assert.equal(ownerStatusLabel({ reviewCount: 0, sessionCount: 0 }, []), '空闲')
})
