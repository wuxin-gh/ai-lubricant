// Worker 集成测试：通过 mountWorker 走真实 orca.panels 请求链路，
// 覆盖真实只读 DB、结构化错误、JSON 体积、缓存与 WAL 最新数据可见性。
import { createHash } from 'node:crypto'
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { assert, mockHost, mountWorker, test } from 'orca/testing'
import * as main from './worker.ts'
import { DEFAULT_DB_PATH, DEFAULT_TAXONOMY_PATH } from './service.ts'
import { createOpenEditorHandler, pickEditorWorkspace } from './open-editor.ts'

function waitMs(ms: number): void {
  Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms)
}

function sha256(path: string): string {
  if (!existsSync(path)) return 'missing'
  return createHash('sha256').update(readFileSync(path)).digest('hex')
}

test('结构化错误：DB 缺失返回 db_missing，损坏文件返回 db_* 且面板可读', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'req-mindmap-missing-'))
  try {
    const missing = join(dir, 'nope.db')
    const worker = await mountWorker(main, {
      host: mockHost({ settings: { dbPath: missing, taxonomyPath: '' } })
    })
    const stats = await worker.request('stats')
    assert.equal(stats.ok, false)
    if (!stats.ok) {
      assert.equal(stats.error.code, 'db_missing')
      assert.equal(stats.error.dbPath, missing)
      assert.ok(stats.error.message.includes('不存在') || stats.error.message.includes('nope.db'))
    }
    const root = await worker.request('tree.root')
    assert.equal(root.ok, false)
    if (!root.ok) assert.equal(root.error.code, 'db_missing')
    const search = await worker.request('search', { q: '登录' })
    assert.equal(search.ok, false)
    if (!search.ok) assert.equal(search.error.code, 'db_missing')
    const children = await worker.request('tree.children', { id: 'root' })
    assert.equal(children.ok, false)
    if (!children.ok) assert.equal(children.error.code, 'db_missing')
    const detail = await worker.request('node.detail', { id: 'root' })
    assert.equal(detail.ok, false)
    if (!detail.ok) assert.equal(detail.error.code, 'db_missing')
    assert.equal(worker.refusals.length, 0)
    await worker.deactivate()

    // 损坏的数据库文件：不能崩，返回结构化错误
    const badFile = join(dir, 'broken.db')
    writeFileSync(badFile, 'this is not a sqlite database')
    const worker2 = await mountWorker(main, {
      host: mockHost({ settings: { dbPath: badFile, taxonomyPath: '' } })
    })
    const stats2 = await worker2.request('stats')
    assert.equal(stats2.ok, false)
    if (!stats2.ok) {
      assert.ok(['db_open_failed', 'db_query_failed'].includes(stats2.error.code), `错误码：${stats2.error.code}`)
      assert.ok(stats2.error.message.length > 0)
    }
    assert.equal(existsSync(badFile), true)
    await worker2.deactivate()
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('参数错误与未知节点：返回 invalid_request / not_found，不抛未捕获异常', async () => {
  const worker = await mountWorker(main, {
    host: mockHost({ settings: { dbPath: DEFAULT_DB_PATH, taxonomyPath: DEFAULT_TAXONOMY_PATH } })
  })
  try {
    const empty = await worker.request('tree.children', { id: '' })
    assert.equal(empty.ok, false)
    if (!empty.ok) assert.equal(empty.error.code, 'invalid_request')
    const noId = await worker.request('node.detail', { id: '' })
    assert.equal(noId.ok, false)
    if (!noId.ok) assert.equal(noId.error.code, 'invalid_request')
    const missing = await worker.request('node.detail', { id: 'SPEC-NOT-EXIST/AC-99' })
    assert.equal(missing.ok, false)
    if (!missing.ok) {
      assert.equal(missing.error.code, 'not_found')
      assert.ok(missing.error.message.includes('SPEC-NOT-EXIST/AC-99'))
    }
    const badChildren = await worker.request('tree.children', { id: 'what-is-this' })
    assert.equal(badChildren.ok, false)
    if (!badChildren.ok) assert.equal(badChildren.error.code, 'not_found')
  } finally {
    await worker.deactivate()
  }
})

test('真实 DB 只读：首屏、懒加载切片、搜索、详情响应均 <1MiB 且数据来自真实库', async () => {
  // 复制一份到临时目录做「不写库」校验（避免外部进程同时写原库干扰断言）
  const dir = mkdtempSync(join(tmpdir(), 'req-mindmap-ro-'))
  const copyDb = join(dir, 'workbench.db')
  copyFileSync(DEFAULT_DB_PATH, copyDb)
  for (const suffix of ['-wal', '-shm']) {
    if (existsSync(DEFAULT_DB_PATH + suffix)) copyFileSync(DEFAULT_DB_PATH + suffix, copyDb + suffix)
  }
  const before = { db: sha256(copyDb), wal: sha256(copyDb + '-wal'), shm: sha256(copyDb + '-shm') }
  const worker = await mountWorker(main, {
    host: mockHost({ settings: { dbPath: copyDb, taxonomyPath: DEFAULT_TAXONOMY_PATH } })
  })
  try {
    const t0 = Date.now()
    const root = await worker.request('tree.root')
    const firstMs = Date.now() - t0
    assert.equal(root.ok, true)
    if (!root.ok) return
    assert.ok(firstMs < 2000, `首屏请求过慢：${firstMs}ms`)
    assert.equal(root.root.id, 'root')
    assert.ok(root.children.length >= 15, `模块数异常：${root.children.length}`)
    assert.ok(root.children.every((c) => c.kind === 'module' && c.id.startsWith('icc/')))
    assert.equal(root.db.driver, 'node:sqlite')
    assert.equal(root.db.exists, true)
    assert.equal(root.db.taxonomyLoaded, true)
    assert.ok(JSON.stringify(root).length < 1024 * 1024)

    const stats = await worker.request('stats')
    assert.equal(stats.ok, true)
    if (!stats.ok) return
    assert.ok(stats.counts.specs >= 50)
    assert.ok(stats.counts.reqs >= 407)
    assert.ok(stats.counts.testcases >= 7907)
    assert.ok(stats.counts.testpoints >= 7874)
    assert.equal(stats.counts.testcaseSpecMounted + stats.counts.testcaseReqMounted, stats.counts.testcases)
    assert.ok(stats.coverage.specsMapped >= 50)
    assert.ok(JSON.stringify(stats).length < 1024 * 1024)

    // 缓存命中：短时间内重复请求不重新加载
    const loadedAt1 = stats.db.loadedAt
    waitMs(15)
    const stats2 = await worker.request('stats')
    assert.equal(stats2.ok, true)
    if (stats2.ok) assert.equal(stats2.db.loadedAt, loadedAt1)

    // 懒加载树切片
    const mod = root.children.find((c) => c.id === 'icc/ACCOUNT') ?? root.children[0]
    const subs = await worker.request('tree.children', { id: mod.id })
    assert.equal(subs.ok, true)
    if (!subs.ok) return
    assert.ok(subs.children.length >= 1)
    assert.ok(JSON.stringify(subs).length < 1024 * 1024)

    // 找一个有 AC 与用例的 SPEC（沿真实树懒加载展开）
    let specNode = null as (typeof subs.children)[number] | null
    for (const m of root.children) {
      const ms = await worker.request('tree.children', { id: m.id })
      if (!ms.ok) continue
      for (const sm of ms.children) {
        const ss = await worker.request('tree.children', { id: sm.id })
        if (!ss.ok) continue
        const sp = ss.children.find((c) => c.kind === 'spec' && c.tcCount > 0 && c.childCount > 0)
        if (sp) {
          specNode = sp
          break
        }
      }
      if (specNode) break
    }
    assert.ok(specNode, '应能找到有 FR/用例的 SPEC')
    const frs = await worker.request('tree.children', { id: specNode!.id })
    assert.equal(frs.ok, true)
    if (!frs.ok) return
    assert.ok(frs.children.length > 0 && frs.children.every((c) => c.kind === 'fr'))
    assert.ok(JSON.stringify(frs).length < 1024 * 1024)
    const firstFr = frs.children.find((f) => f.childCount > 0)!
    const acs = await worker.request('tree.children', { id: firstFr.id })
    assert.equal(acs.ok, true)
    if (!acs.ok) return
    const acNode = acs.children.find((a) => a.kind === 'ac' && a.tcCount > 0)!
    assert.ok(acNode)
    const acChildren = await worker.request('tree.children', { id: acNode.id })
    assert.equal(acChildren.ok, true)
    if (!acChildren.ok) return
    assert.ok(acChildren.children.some((c) => c.kind === 'tc'))
    const tcNode = acChildren.children.find((c) => c.kind === 'tc')!
    assert.ok((tcNode.badges?.length ?? 0) >= 3)
    assert.ok(JSON.stringify(acChildren).length < 1024 * 1024)

    // REQ 挂载的用例可见
    let reqFound = false
    for (const m of root.children) {
      const ms = await worker.request('tree.children', { id: m.id })
      if (!ms.ok) continue
      for (const sm of ms.children) {
        const ss = await worker.request('tree.children', { id: sm.id })
        if (!ss.ok) continue
        const rg = ss.children.find((c) => c.kind === 'reqgroup')
        if (!rg) continue
        const reqs = await worker.request('tree.children', { id: rg.id })
        if (!reqs.ok || reqs.children.length === 0) continue
        const reqNode = reqs.children.find((r) => r.kind === 'req' && r.tcCount > 0)!
        assert.ok(reqNode, 'REQ 节点应带用例数')
        const reqChildren = await worker.request('tree.children', { id: reqNode.id })
        assert.equal(reqChildren.ok, true)
        if (reqChildren.ok) {
          assert.ok(reqChildren.children.some((c) => c.kind === 'tc'), 'REQ 下应展示挂载用例')
          assert.ok(JSON.stringify(reqChildren).length < 1024 * 1024)
        }
        reqFound = true
        break
      }
      if (reqFound) break
    }
    assert.equal(reqFound, true, '应能找到 REQ 分组与挂载用例')

    // 搜索 / 详情
    const search = await worker.request('search', { q: '登录', limit: 10 })
    assert.equal(search.ok, true)
    if (!search.ok) return
    assert.ok(search.total > 0 && search.hits.length <= 10)
    assert.ok(search.tookMs < 300, `搜索耗时 ${search.tookMs}ms`)
    assert.ok(JSON.stringify(search).length < 1024 * 1024)

    const specDetail = await worker.request('node.detail', { id: specNode!.id })
    assert.equal(specDetail.ok, true)
    if (specDetail.ok) assert.equal(specDetail.detail.kind, 'spec')
    assert.ok(JSON.stringify(specDetail).length < 1024 * 1024)
    const acDetail = await worker.request('node.detail', { id: acNode.id })
    assert.equal(acDetail.ok, true)
    if (acDetail.ok) assert.equal(acDetail.detail.kind, 'ac')
    assert.ok(JSON.stringify(acDetail).length < 1024 * 1024)
    const tcDetail = await worker.request('node.detail', { id: tcNode.id })
    assert.equal(tcDetail.ok, true)
    if (tcDetail.ok) assert.equal(tcDetail.detail.kind, 'tc')
    assert.ok(JSON.stringify(tcDetail).length < 1024 * 1024)

    // 只读校验：worker 请求后拷贝的 db/wal/shm 字节完全未变
    assert.equal(sha256(copyDb), before.db, 'DB 文件不应被 worker 修改')
    assert.equal(sha256(copyDb + '-wal'), before.wal, 'WAL 文件不应被 worker 修改')
    assert.ok(before.shm !== 'missing')
    assert.equal(worker.refusals.length, 0)
    void statSync(copyDb).size
  } finally {
    await worker.deactivate()
    rmSync(dir, { recursive: true, force: true })
  }
})

test('缓存刷新：其他连接写入 WAL 后，下一次请求立即看到最新数据', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'req-mindmap-wal-'))
  const copyDb = join(dir, 'workbench.db')
  copyFileSync(DEFAULT_DB_PATH, copyDb)
  for (const suffix of ['-wal', '-shm']) {
    if (existsSync(DEFAULT_DB_PATH + suffix)) copyFileSync(DEFAULT_DB_PATH + suffix, copyDb + suffix)
  }
  const worker = await mountWorker(main, {
    host: mockHost({ settings: { dbPath: copyDb, taxonomyPath: DEFAULT_TAXONOMY_PATH } })
  })
  let writer: any = null
  try {
    const root = await worker.request('tree.root')
    assert.equal(root.ok, true)
    if (!root.ok) return
    const specId = 'SPEC-AUTH-ACCOUNT'
    const detail1 = await worker.request('node.detail', { id: specId })
    assert.equal(detail1.ok, true)
    if (!detail1.ok) return
    assert.equal(detail1.detail.kind, 'spec')
    const titleBefore = detail1.detail.kind === 'spec' ? detail1.detail.title : ''
    assert.ok(titleBefore.length > 0)

    // 用真实 SQLite 连接向临时副本的 WAL 写入一条更新
    const sqlite: any = await import('node:sqlite')
    writer = new sqlite.DatabaseSync(copyDb)
    writer.exec('PRAGMA busy_timeout = 3000')
    const row = writer.prepare("select data from items where kind = 'reqSpecs' and item_key = ?").get(specId)
    assert.ok(row && typeof row.data === 'string')
    const data = JSON.parse(row.data)
    const marker = `【WAL-${Date.now()}】`
    data.title = `${data.title}${marker}`
    writer.prepare("update items set data = ? where kind = 'reqSpecs' and item_key = ?").run(JSON.stringify(data), specId)
    writer.close()
    writer = null

    // 不传 refresh 也应因 WAL 签名变化而重新加载
    const detail2 = await worker.request('node.detail', { id: specId })
    assert.equal(detail2.ok, true)
    if (detail2.ok && detail2.detail.kind === 'spec') {
      assert.ok(detail2.detail.title.endsWith(marker), '应读到 WAL 中最新标题')
    }
    const stats = await worker.request('stats')
    assert.equal(stats.ok, true)
    if (stats.ok) assert.ok(stats.db.walSizeBytes > 0)
  } finally {
    try {
      writer?.close()
    } catch {
      /* ignore */
    }
    await worker.deactivate()
    rmSync(dir, { recursive: true, force: true })
  }
})

// ── 编辑区全宽：open.editor / 命令 / 占位文件 / 错误处理 ─────────────────────
// 只用 mock host 与临时目录，不触碰真实工作区（/Users/wuxin/Desktop/work）。

test('open.editor：优先当前聚焦工作区写占位文件并 editor.open，已存在复用不覆盖', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'req-mindmap-editor-focus-'))
  try {
    const focusDir = join(dir, 'focus-ws')
    const workDir = join(dir, 'work-ws')
    mkdirSync(focusDir)
    mkdirSync(workDir)
    const focusId = 'repo-1::focus'
    const host = mockHost({
      capabilities: ['settings:own', 'workspace:read', 'workspace:write'],
      results: {
        'workspace.readContext': { workspaceId: focusId, branch: 'main', displayName: 'focus', terminals: [] },
        'workspace.list': {
          workspaces: [
            { id: 'repo-2::work', kind: 'worktree', name: 'work', path: workDir, branch: 'main', hostId: 'local' },
            { id: focusId, kind: 'worktree', name: 'focus', path: focusDir, branch: 'main', hostId: 'local' }
          ],
          truncated: false
        },
        'editor.open': { opened: true }
      }
    })
    const worker = await mountWorker(main, {
      host,
      commands: ['req-mindmap.openInEditor']
    })
    try {
      const res = await worker.request('open.editor')
      assert.equal(res.ok, true)
      if (!res.ok) return
      assert.equal(res.opened, true)
      assert.equal(res.workspaceId, focusId)
      assert.equal(res.workspacePath, focusDir)
      assert.equal(res.path, join(focusDir, '.reqmind.reqmap'))
      assert.equal(res.created, true)
      assert.equal(readFileSync(res.path, 'utf8'), '{"reqMindmap":1}\n')
      const openCalls = host.callsOf('editor.open') as { workspaceId: string; path: string }[]
      assert.equal(openCalls.length, 1)
      assert.equal(openCalls[0].workspaceId, focusId)
      assert.equal(openCalls[0].path, '.reqmind.reqmap')
      assert.equal(host.refusals.length, 0, `refusals: ${JSON.stringify(host.refusals)}`)
      // 其他工作区没有被写占位文件
      assert.equal(existsSync(join(workDir, '.reqmind.reqmap')), false)

      // 已存在时不覆盖，created=false
      writeFileSync(res.path, '{"reqMindmap":1,"note":"keep"}\n')
      const res2 = await worker.request('open.editor')
      assert.equal(res2.ok, true)
      if (res2.ok) {
        assert.equal(res2.created, false)
        assert.equal(readFileSync(res2.path, 'utf8'), '{"reqMindmap":1,"note":"keep"}\n')
      }

      // 命令走同一实现
      const cmd = await worker.command('req-mindmap.openInEditor')
      assert.ok(typeof cmd === 'string' && cmd.includes('已在编辑区打开'), `命令返回：${String(cmd)}`)
      assert.equal((host.callsOf('editor.open') as unknown[]).length, 3)
    } finally {
      await worker.deactivate()
    }
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }
})

test('open.editor：无聚焦工作区时回退 /Users/wuxin/Desktop/work，再回退任意本地工作区；无工作区返回结构化错误', async () => {
  // 1) 纯函数选择逻辑：聚焦 → 首选路径 → 任意本地 → null
  const mk = (id: string, path: string, hostId: string | null = 'local') => ({
    id,
    kind: 'worktree' as const,
    name: id,
    path,
    branch: 'main' as string | null,
    hostId
  })
  const all = (path: string) => path.startsWith('/')
  const preferred = pickEditorWorkspace(
    null,
    { workspaces: [mk('a', '/tmp/other'), mk('w', '/Users/wuxin/Desktop/work/')] },
    all
  )
  assert.equal(preferred.workspace?.id, 'w')
  const anyLocal = pickEditorWorkspace(
    null,
    { workspaces: [mk('ssh', '/remote/ws', 'ssh:prod'), mk('b', '/tmp/other')] },
    all
  )
  assert.equal(anyLocal.workspace?.id, 'b')
  const none = pickEditorWorkspace(null, { workspaces: [] }, all)
  assert.equal(none.workspace, null)
  assert.equal(none.reason, 'no_workspace')
  // 聚焦工作区不可写（不存在）时回退
  const fallback = pickEditorWorkspace(
    { workspaceId: 'missing' },
    { workspaces: [mk('ok', '/tmp/ok')] },
    (p) => p === '/tmp/ok'
  )
  assert.equal(fallback.workspace?.id, 'ok')

  // 2) handler：无工作区错误
  const handlerNoWs = createOpenEditorHandler({
    readContext: async () => null,
    listWorkspaces: async () => ({ workspaces: [] }),
    openEditor: async () => {
      throw new Error('不应调用 editor.open')
    }
  })
  const noWs = await handlerNoWs()
  assert.equal(noWs.ok, false)
  if (!noWs.ok) {
    assert.equal(noWs.error.code, 'no_workspace')
    assert.ok(noWs.error.message.includes('工作区'))
  }

  // 3) handler：list 失败 / editor.open 失败 都返回结构化错误
  const handlerListFail = createOpenEditorHandler({
    readContext: async () => null,
    listWorkspaces: async () => {
      throw Object.assign(new Error('host down'), { code: 'unavailable' })
    },
    openEditor: async () => ({ opened: true })
  })
  const listFail = await handlerListFail()
  assert.equal(listFail.ok, false)
  if (!listFail.ok) assert.equal(listFail.error.code, 'unavailable')

  const dir = mkdtempSync(join(tmpdir(), 'req-mindmap-editor-fail-'))
  try {
    const handlerOpenFail = createOpenEditorHandler({
      readContext: async () => null,
      listWorkspaces: async () => ({ workspaces: [mk('x', dir)] }),
      openEditor: async () => {
        throw Object.assign(new Error('desktop app only'), { code: 'unavailable' })
      },
      isDirectory: (p) => p === dir
    })
    const openFail = await handlerOpenFail()
    assert.equal(openFail.ok, false)
    if (!openFail.ok) {
      assert.equal(openFail.error.code, 'unavailable')
      assert.ok(openFail.error.message.includes('打开编辑区失败'))
    }
  } finally {
    rmSync(dir, { recursive: true, force: true })
  }

  // 4) mountWorker：无工作区的真实 host 路径
  const host = mockHost({
    capabilities: ['settings:own', 'workspace:read', 'workspace:write'],
    results: {
      'workspace.readContext': null,
      'workspace.list': { workspaces: [], truncated: false }
    }
  })
  const worker = await mountWorker(main, { host, commands: ['req-mindmap.openInEditor'] })
  try {
    const res = await worker.request('open.editor')
    assert.equal(res.ok, false)
    if (!res.ok) assert.equal(res.error.code, 'no_workspace')
    const cmd = await worker.command('req-mindmap.openInEditor')
    assert.ok(typeof cmd === 'string' && cmd.includes('无法在编辑区打开'))
    assert.equal(host.refusals.length, 0, `refusals: ${JSON.stringify(host.refusals)}`)
  } finally {
    await worker.deactivate()
  }
})
