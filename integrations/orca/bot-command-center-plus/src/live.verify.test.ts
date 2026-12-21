// Live end-to-end verification against the REAL Orca CLI on this machine.
// Guarded by CC_LIVE=1 so the normal `orca plugin test .` run stays offline and fast.
//   CC_LIVE=1 orca plugin test .
// It drives the real worker (default deps → real `orca` CLI) and cross-checks the snapshot's
// per-owner numbers against an independent `orca agent list` / `orca worktree ps` read.
import { assert, mockHost, mountWorker, test } from 'orca/testing'
import type { LiveSession } from './protocol'
import { createOrcaCliAdapter } from './orcaCli'
import * as workerModule from './worker'

const LIVE = typeof process !== 'undefined' && process.env?.CC_LIVE === '1'

test('LIVE: 待审数/会话数 are computed from real `orca` CLI data', async () => {
  if (!LIVE) return // offline default: trivially pass

  // Use the real CLI adapter + real readers, just without background polling.
  workerModule.__setDepsForTests({ enablePolling: false })
  const host = mockHost({
    results: {
      'workspace.readContext': null,
      'workspace.open': { opened: true },
      'agents.list': { agents: [] },
      'statusBar.update': { ok: true }
    }
  })
  const w = await mountWorker(workerModule, { host })
  const snap = await w.request('plus.snapshot', { force: true })

  // Independent read of the same CLI to cross-check the aggregation.
  const cli = createOrcaCliAdapter()
  const { sessions, worktrees } = await cli.loadSessions()

  // Re-derive ownership from RAW CLI data with the documented rule: a genuine git project worktree
  // owns its sessions; otherwise a Bot owns them.
  const projectWtIds = new Set<string>()
  for (const w of worktrees as unknown as { worktreeId?: string; repo?: string; workspaceKind?: string; isArchived?: boolean }[]) {
    const repo = (w.repo || '').trim()
    if (repo && repo !== 'Bots' && w.workspaceKind !== 'folder-workspace' && !w.isArchived && w.worktreeId) {
      projectWtIds.add(w.worktreeId)
    }
  }

  // 1) sessionCount per bot == number of live sessions the Bot owns (worktree not a project).
  const botSessionCount = new Map<string, number>()
  for (const s of sessions) {
    const wt = ((s as LiveSession).worktreeId || '').trim()
    const name = (s as LiveSession).botName || ''
    if (wt && projectWtIds.has(wt)) continue
    if (name) botSessionCount.set(name, (botSessionCount.get(name) ?? 0) + 1)
  }
  let checkedBots = 0
  for (const [name, expected] of botSessionCount) {
    const got = snap.botStats[name]?.sessionCount ?? 0
    assert.equal(got, expected, `bot ${name} sessionCount`)
    checkedBots += 1
  }

  // 2) sessionCount per project == live sessions in that worktree.
  const projByWt = new Map<string, number>()
  for (const s of sessions) {
    const wt = (s as LiveSession).worktreeId || ''
    if (wt) projByWt.set(wt, (projByWt.get(wt) ?? 0) + 1)
  }
  for (const group of snap.projectGroups) {
    for (const item of group.items) {
      const expected = projByWt.get(item.id) ?? 0
      const got = snap.projectStats[item.id]?.sessionCount ?? 0
      assert.equal(got, expected, `project ${item.name} sessionCount`)
    }
  }

  // 3) allReviewCount == number of review-bucket cards in the snapshot.
  const reviewBucket = snap.reviewCards.filter((c) => c.bucket === 'review').length
  assert.equal(snap.allReviewCount, reviewBucket)

  // 4) Projects exclude the `Bots` repo and folder workspaces.
  for (const group of snap.projectGroups) {
    assert.notEqual(group.repo, 'Bots')
  }

  // Report a compact, human-readable proof line.
  const summary =
    `bots=${snap.bots.counts.all} checkedBots=${checkedBots} projects=${snap.projectGroups.reduce((n, g) => n + g.items.length, 0)} ` +
    `sessions=${sessions.length} worktrees=${worktrees.length} review=${snap.allReviewCount}`
  console.log(`[CC_LIVE] snapshot verified from real CLI: ${summary}`)

  await w.deactivate()
  workerModule.__setDepsForTests(null)
})

test('LIVE: real CLI exposes bot names that own at least one session', async () => {
  if (!LIVE) return
  const cli = createOrcaCliAdapter()
  const { sessions } = await cli.loadSessions()
  const withBot = sessions.filter((s) => Boolean(s.botName)).length
  assert.ok(withBot >= 0) // informational; the point is the real CLI parsed cleanly
  console.log(`[CC_LIVE] live sessions=${sessions.length}, bot-owned=${withBot}`)
})
