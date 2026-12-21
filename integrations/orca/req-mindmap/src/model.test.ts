// 数据层集成测试：直接只读打开真实 workbench.db，验证映射、懒加载、搜索、详情、统计与错误处理。
import { readFileSync } from 'node:fs'
import { assert, test } from 'orca/testing'
import { openWorkbench } from './db.ts'
import type { StoreAdapter } from './db.ts'
import { buildModel, emptyTaxonomy, ModelError, parseTaxonomy } from './model.ts'
import type { ReqModelIndex } from './model.ts'
import { DEFAULT_DB_PATH, DEFAULT_TAXONOMY_PATH } from './service.ts'
import type { DbInfo, Detail, ErrorInfo } from './protocol.ts'

interface RealData {
  adapter: StoreAdapter
  raw: ReturnType<StoreAdapter['loadAll']>
  taxText: string
  model: ReqModelIndex
}

let cached: Promise<RealData> | null = null

function loadReal(): Promise<RealData> {
  if (!cached) {
    cached = (async () => {
      const adapter = await openWorkbench(DEFAULT_DB_PATH)
      const raw = adapter.loadAll()
      const taxText = readFileSync(DEFAULT_TAXONOMY_PATH, 'utf8')
      const subIds = new Set(raw.hierarchy.filter((h) => h.level === 'submodule').map((h) => h.id))
      const model = buildModel(raw, parseTaxonomy(taxText, subIds))
      return { adapter, raw, taxText, model }
    })()
  }
  return cached
}

const dbStub: DbInfo = {
  path: DEFAULT_DB_PATH,
  exists: true,
  sizeBytes: 1,
  mtimeMs: 1,
  walSizeBytes: 1,
  snapshot: false,
  driver: 'node:sqlite',
  taxonomyPath: DEFAULT_TAXONOMY_PATH,
  taxonomyLoaded: true,
  loadedAt: 1,
  loadMs: 1
}

function expectModelError(fn: () => unknown, code: string): void {
  try {
    fn()
  } catch (err) {
    assert.ok(err instanceof ModelError, `期望 ModelError，实际：${String(err)}`)
    assert.equal(err.code, code)
    return
  }
  assert.ok(false, '期望抛出 ModelError，但没有抛出')
}

test('真实 DB：需求页/FR/AC/REQ/用例/测试点全量载入且每个需求页落到真实子模块', async () => {
  const { raw, model, taxText, adapter } = await loadReal()
  const taxSubIds = new Set(raw.hierarchy.filter((h) => h.level === 'submodule').map((h) => h.id))
  const tax = parseTaxonomy(taxText, taxSubIds)
  assert.equal(tax.loaded, true)
  assert.ok(tax.groupsCount > 0)

  // 数量与真实库一致（实测：51 需求页 / 913 FR / 3310 AC / 407 REQ / 7907 用例 / 7874 测试点）
  assert.ok(raw.specs.length >= 50, `需求页数量异常：${raw.specs.length}`)
  assert.ok(raw.reqs.length >= 407, `REQ 数量异常：${raw.reqs.length}`)
  assert.ok(raw.tcRows.length >= 7907, `用例数量异常：${raw.tcRows.length}`)
  assert.equal(model.specs.length, raw.specs.length)
  assert.equal(model.reqById.size, raw.reqs.length)
  assert.equal(raw.tcRows.length, raw.tcMounted.total)
  assert.ok(raw.tpMounted.total >= 7874, `测试点数量异常：${raw.tpMounted.total}`)

  // 全量映射：当前库 0 未映射、0 失联 parent
  assert.equal(model.unmappedSpecs.length, 0, '不应有未映射需求页')
  assert.equal(model.unmappedReqs.length, 0, '不应有未映射 REQ')
  assert.equal(model.orphanParents.length, 0, '不应有失联的用例/测试点 parent')
  for (const spec of model.specs) {
    assert.ok(spec.placement.subId, `${spec.specId} 未映射`)
    assert.ok(model.submoduleById.has(spec.placement.subId), `${spec.specId} 指向不存在的子模块 ${spec.placement.subId}`)
    assert.ok(model.moduleById.has(spec.moduleCode), `${spec.specId} moduleCode 不存在`)
  }
  // 两个 taxonomy 未直接覆盖的需求页通过真实数据回退命中
  const sandbox = model.specById.get('SPEC-GAP-SANDBOX')
  if (sandbox) assert.equal(sandbox.placement.subId, 'icc/PLATFORM/SANDBOX')
  const wall = model.specById.get('SPEC-WALL-1.2.0')
  if (wall) {
    assert.equal(wall.placement.subId, 'icc/WALL/WALL-LIST')
    assert.equal(wall.placement.source, 'requirementIds')
  }
  // 所有用例/测试点 parent 均可在模型里找到
  for (const parent of raw.tcCountByParent.keys()) {
    assert.ok(model.acById.has(parent) || model.reqById.has(parent), `用例 parent 未挂载：${parent}`)
  }
  for (const acId of raw.tpCountByAc.keys()) {
    assert.ok(model.acById.has(acId) || model.reqById.has(acId), `测试点 ac_id 未挂载：${acId}`)
  }
  // REQ 挂载用例全部可见
  let reqCases = 0
  for (const req of model.reqById.values()) reqCases += req.tcCount
  assert.equal(reqCases, raw.tcMounted.req)
  assert.ok(raw.tcMounted.req > 0)
  // 真实 DB 可查询（只读连接仍然可用）
  assert.ok(adapter.testcasesByParent(model.allAcs[0].fullId).length >= 0)
})

test('映射回退：taxonomy 缺失时仍不丢数据，未映射节点可展示', async () => {
  const { raw } = await loadReal()
  const model = buildModel(raw, emptyTaxonomy())
  assert.equal(model.specs.length, raw.specs.length)
  assert.ok(model.unmappedSpecs.length > 0, '没有 taxonomy 时应出现未映射需求页')
  assert.equal(model.hasUnmapped, true)
  const rootChildren = model.childrenOf('root', null as unknown as StoreAdapter)
  assert.ok(rootChildren.some((c) => c.id === 'unmapped' && c.label === '未映射'))
  const unmappedChildren = model.childrenOf('unmapped', null as unknown as StoreAdapter)
  assert.ok(unmappedChildren.length >= model.unmappedSpecs.length)
  // 其他通过 requirementIds / spec.module 仍能命中真实子模块
  const wall = model.specById.get('SPEC-WALL-1.2.0')
  if (wall) assert.equal(wall.placement.subId, 'icc/WALL/WALL-LIST')
  const sandbox = model.specById.get('SPEC-GAP-SANDBOX')
  if (sandbox) assert.equal(sandbox.placement.subId, 'icc/PLATFORM/SANDBOX')
  // 无 taxonomy 的未映射详情可打开
  const detail = model.detail('unmapped', null as unknown as StoreAdapter)
  assert.equal(detail.kind, 'module')
  assert.equal(detail.id, 'unmapped')
})

test('taxonomy 解析：容错非法 JSON / 数组 matchFr / 不存在的子模块', () => {
  assert.equal(parseTaxonomy('not-json', new Set()).loaded, false)
  const tax = parseTaxonomy(
    JSON.stringify({
      domains: [
        {
          code: 'ACCOUNT',
          name: '用户中心',
          groups: [
            { code: 'LOGIN', name: '登录', match: ['SPEC-A'], matchFr: { 'SPEC-B': ['FR-1'] } },
            { code: 'ODD', name: '异常', matchFr: ['SANDBOX'] },
            { code: 'GHOST', match: ['SPEC-C'] }
          ]
        }
      ]
    }),
    new Set(['icc/ACCOUNT/LOGIN', 'icc/ACCOUNT/ODD'])
  )
  assert.equal(tax.loaded, true)
  assert.deepEqual(tax.whole.get('SPEC-A'), ['icc/ACCOUNT/LOGIN'])
  assert.deepEqual(tax.byFr.get('SPEC-B'), [{ subId: 'icc/ACCOUNT/LOGIN', frIds: ['FR-1'] }])
  assert.equal(tax.whole.get('SPEC-C'), undefined, '不在 hierarchy 的子模块不应产生归属')
  assert.equal(tax.groupName.get('icc/ACCOUNT/ODD'), '异常')
})

test('懒加载：树按层级展开，AC/REQ 均可展开到测试点与用例且计数与 DB 完全一致', async () => {
  const { raw, model, adapter } = await loadReal()
  const root = model.rootSummary()
  assert.equal(root.hasChildren, true)
  assert.equal(root.childCount, model.modules.length + (model.hasUnmapped ? 1 : 0))
  assert.equal(root.tcCount, raw.tcRows.length)
  const moduleNodes = model.childrenOf('root', adapter)
  assert.equal(moduleNodes.length, model.modules.length + (model.hasUnmapped ? 1 : 0))
  assert.ok(moduleNodes.every((n) => n.kind === 'module'))
  assert.ok(moduleNodes.every((n) => JSON.stringify(n).length < 4000))

  // 模块 → 子模块
  const module = model.modules.find((m) => m.submodules.length > 0 && m.submodules.some((s) => s.specs.length > 0))!
  const subNodes = model.childrenOf(module.id, adapter)
  assert.equal(subNodes.length, module.submodules.length)
  const sub = module.submodules.find((s) => s.specs.length > 0)!
  const subChildren = model.childrenOf(sub.id, adapter)
  assert.equal(subChildren.length, sub.specs.length + (sub.reqs.length > 0 ? 1 : 0))
  assert.ok(subChildren.some((c) => c.kind === 'spec'))
  if (sub.reqs.length > 0) {
    const rg = subChildren.find((c) => c.kind === 'reqgroup')!
    assert.equal(rg.childCount, sub.reqs.length)
    const reqChildren = model.childrenOf(rg.id, adapter)
    assert.equal(reqChildren.length, sub.reqs.length)
    assert.ok(reqChildren.every((n) => n.kind === 'req'))
  }

  // SPEC → FR → AC
  const spec = model.specs.find((s) => s.frs.length > 0 && s.frs.some((f) => f.acs.length > 0))!
  const frNodes = model.childrenOf(spec.specId, adapter)
  assert.equal(frNodes.length, spec.frs.length + spec.orphanAcs.length)
  const fr = spec.frs.find((f) => f.acs.length > 0)!
  const acNodes = model.childrenOf(fr.fullId, adapter)
  assert.equal(acNodes.length, fr.acs.length)
  assert.ok(acNodes.every((n) => n.kind === 'ac' && n.code && n.badges?.some((b) => ['必须', '应当', '延后', '未分档'].includes(b.text))))

  // AC 下有测试点分组 + 用例
  const ac = model.allAcs.find((a) => a.tcCount > 0 && a.tpCount > 0)!
  const acChildren = model.childrenOf(ac.fullId, adapter)
  const tpGroup = acChildren.find((c) => c.kind === 'tpgroup')
  assert.ok(tpGroup, 'AC 应包含测试点分组')
  assert.equal(tpGroup!.childCount, ac.tpCount)
  const acTcs = acChildren.filter((c) => c.kind === 'tc')
  assert.equal(acTcs.length, ac.tcCount)
  assert.equal(acChildren.length, ac.tcCount + 1)
  for (const tc of acTcs) {
    assert.equal(tc.id.startsWith('tc:'), true)
    assert.ok(tc.badges?.some((b) => /^P[0-3]$/.test(b.text)), '用例卡片应带优先级徽标')
    assert.ok(tc.badges?.some((b) => ['自动化', '半自动', '手动', '混合', '未标注'].includes(b.text)), '用例卡片应带执行方式')
    assert.ok(tc.badges?.some((b) => ['草稿', '已评审', '已执行', '阻塞', '未知'].includes(b.text)), '用例卡片应带状态')
  }
  const tpNodes = model.childrenOf(tpGroup!.id, adapter)
  assert.equal(tpNodes.length, ac.tpCount)
  assert.ok(tpNodes.every((n) => n.kind === 'tp' && n.tpCount === 1))
  const acChildren2 = model.childrenOf(ac.fullId, adapter)
  assert.equal(acChildren2.length, acChildren.length, '重复请求同一节点应保持稳定')

  // 抽样 AC 详情的测试点/用例数与懒加载子节点数一致
  const ackDetail = model.detail(ac.fullId, adapter) as Extract<Detail, { kind: 'ac' }>
  assert.equal(ackDetail.casesTotal, ac.tcCount)
  assert.equal(ackDetail.testcases.length, ac.tcCount)
  assert.equal(ackDetail.testpoints.total, ac.tpCount)
  assert.equal(ackDetail.testpoints.items.length, ac.tpCount)
  assert.equal(ackDetail.testcases.length, acTcs.length)

  // REQ 展开：测试点分组 + 挂载用例
  const req = [...model.reqById.values()].find((r) => r.tcCount > 0 && r.tpCount > 0)!
  const reqChildren = model.childrenOf(req.reqId, adapter)
  assert.equal(reqChildren.length, req.tcCount + 1)
  assert.equal(reqChildren[0].kind, 'tpgroup')
  assert.equal(reqChildren.filter((c) => c.kind === 'tc').length, req.tcCount)

  // 全量核对：所有 AC 与 REQ 的懒加载用例/测试点求和 == DB 真实总数
  let specCaseSum = 0
  let specTpSum = 0
  for (const a of model.allAcs) {
    const tcs = adapter.testcasesByParent(a.fullId).length
    const tps = adapter.testpointsByAc(a.fullId).length
    assert.equal(tcs, a.tcCount, `AC 用例数不一致：${a.fullId}`)
    assert.equal(tps, a.tpCount, `AC 测试点数不一致：${a.fullId}`)
    specCaseSum += tcs
    specTpSum += tps
  }
  assert.equal(specCaseSum, raw.tcMounted.spec)
  assert.equal(specTpSum, raw.tpMounted.ac)
  let reqCaseSum = 0
  let reqTpSum = 0
  for (const r of model.reqById.values()) {
    const tcs = adapter.testcasesByParent(r.reqId)
    const tps = adapter.testpointsByAc(r.reqId)
    assert.equal(tcs.length, r.tcCount, `REQ 用例数不一致：${r.reqId}`)
    assert.equal(tps.length, r.tpCount, `REQ 测试点数不一致：${r.reqId}`)
    for (const tc of tcs) assert.ok(model.tcSummaryFromRow(tc).badges?.some((b) => /^P[0-3]$/.test(b.text)))
    reqCaseSum += tcs.length
    reqTpSum += tps.length
  }
  assert.equal(reqCaseSum, raw.tcMounted.req)
  assert.equal(reqTpSum, raw.tpMounted.req)
})

test('搜索：跨 SPEC/FR/AC/REQ/TC，带祖先路径，limit 生效，耗时 <300ms', async () => {
  const { raw, model } = await loadReal()
  const spec = model.specs[0]
  const r1 = model.search(spec.specId)
  assert.ok(r1.total >= 1)
  assert.equal(r1.hits[0].nodeId, spec.specId)
  assert.equal(r1.hits[0].kind, 'spec')
  assert.ok(r1.hits[0].path.length >= 1 && r1.hits[0].path[0].id === 'root')
  assert.ok(r1.tookMs < 300, `搜索耗时 ${r1.tookMs}ms 超过 300ms`)

  // 用例标题/编号命中
  const tcRow = raw.tcRows.find((r) => r.title.includes('登录') || r.title.includes('卡')) ?? raw.tcRows[0]
  const r2 = model.search(tcRow.case_id)
  const hitTc = r2.hits.find((h) => h.nodeId === `tc:${tcRow.case_id}`)
  assert.ok(hitTc, '按用例编号应能搜到用例')
  assert.equal(hitTc!.kind, 'tc')
  assert.ok(hitTc!.path.length >= 4, '用例命中应带完整祖先路径')
  assert.equal(hitTc!.path[hitTc!.path.length - 1].id, tcRow.parent_tree_id)

  // 中文关键词命中多个层级
  const r3 = model.search('登录', 20)
  assert.ok(r3.total > 0)
  assert.ok(r3.hits.length <= 20)
  assert.ok(r3.hits.every((h) => h.path.length === 0 || h.path[0].id === 'root'))
  const kinds = new Set(r3.hits.map((h) => h.kind))
  assert.ok(kinds.size >= 1)

  // AC 命中
  const ac = model.allAcs.find((a) => (a.criteria || a.title).length > 4)!
  const snippet = (ac.criteria || ac.title).replace(/\s+/g, '').slice(0, 8)
  const r4 = model.search(snippet)
  assert.ok(r4.total > 0, `AC 片段搜索应有命中：${snippet}`)

  // FR 命中
  const fr = model.specs.flatMap((s) => s.frs).find((f) => f.title.length > 5)!
  const r5 = model.search(fr.fullId)
  assert.ok(r5.total > 0 && r5.hits.some((h) => h.kind === 'fr' || h.kind === 'spec' || h.kind === 'ac'))

  // limit 与空查询
  const r6 = model.search('SPEC', 5)
  assert.ok(r6.total > 5)
  assert.equal(r6.hits.length, 5)
  assert.equal(model.search('').total, 0)
  assert.equal(model.search('   ').total, 0)
  assert.equal(model.search('zzz-no-such-token-99999').total, 0)

  // 连续多次搜索稳定 < 300ms
  let maxMs = 0
  for (const q of ['登录', 'SPEC-AUTH', 'AC-1', '验证', tcRow.case_id, '卡']) {
    const r = model.search(q, 30)
    maxMs = Math.max(maxMs, r.tookMs)
    assert.ok(r.tookMs < 300, `搜索「${q}」耗时 ${r.tookMs}ms 超过 300ms`)
  }
  assert.ok(maxMs < 300)
})

test('详情：SPEC / FR / AC / REQ / TC / TP / 测试点分组，均 <1MiB 且内容完整', async () => {
  const { raw, model, adapter } = await loadReal()
  const spec = model.specs.find((s) => s.specId === 'SPEC-AUTH-ACCOUNT') ?? model.specs[0]
  const specDetail = model.detail(spec.specId, adapter)
  assert.equal(specDetail.kind, 'spec')
  if (specDetail.kind === 'spec') {
    assert.equal(specDetail.specId, spec.specId)
    assert.equal(specDetail.counts.frs, spec.counts.frs)
    assert.equal(specDetail.counts.acs, spec.counts.acs)
    assert.equal(specDetail.counts.cases, spec.tcCount)
    assert.equal(specDetail.title, spec.title)
    assert.ok(specDetail.path.length === 3 && specDetail.path[0].id === 'root')
    assert.ok(specDetail.path[2].kind === 'submodule')
    // 关联需求已改为 {id,title} 结构，title 取需求名（缺名回退 id）
    for (const r of specDetail.requirementIds) {
      assert.ok(typeof r.id === 'string' && r.id.length > 0, 'requirementIds 条目应有 id')
      assert.ok(typeof r.title === 'string' && r.title.length > 0, 'requirementIds 条目应有非空 title')
      const known = model.reqById.get(r.id)
      assert.equal(r.title, known ? known.title : r.id)
    }
    assert.ok(JSON.stringify(specDetail).length < 1024 * 1024)
  }

  const fr = spec.frs.find((f) => f.acs.length > 0)!
  const frDetail = model.detail(fr.fullId, adapter)
  assert.equal(frDetail.kind, 'fr')
  if (frDetail.kind === 'fr') {
    assert.equal(frDetail.acCount, fr.acs.length)
    assert.equal(frDetail.acs.length, fr.acs.length)
    assert.equal(frDetail.cases, fr.tcCount)
    assert.equal(frDetail.path[frDetail.path.length - 1].id, spec.specId)
  }

  const ac = model.allAcs.find((a) => a.tcCount >= 2 && a.tpCount >= 1)!
  const acDetail = model.detail(ac.fullId, adapter)
  assert.equal(acDetail.kind, 'ac')
  if (acDetail.kind === 'ac') {
    assert.equal(acDetail.acId, ac.fullId)
    assert.equal(acDetail.specId, ac.specId)
    assert.equal(acDetail.tier, ac.tier)
    assert.ok(acDetail.criteria.length > 0 || acDetail.title.length > 0)
    assert.equal(acDetail.testcases.length, ac.tcCount)
    assert.equal(acDetail.casesTotal, ac.tcCount)
    assert.equal(acDetail.testpoints.total, ac.tpCount)
    assert.equal(acDetail.testpoints.items.length, ac.tpCount)
    assert.ok(acDetail.testpoints.byEndpoint.length > 0)
    assert.ok(Array.isArray(acDetail.brs))
    assert.ok(acDetail.path.length >= 5)
    assert.equal(acDetail.path[0].id, 'root')
    assert.equal(acDetail.path[acDetail.path.length - 1].id, `${ac.specId}#${ac.frId}`)
    assert.ok(JSON.stringify(acDetail).length < 1024 * 1024)
  }

  const req = [...model.reqById.values()].find((r) => r.tcCount >= 2)!
  const reqDetail = model.detail(req.reqId, adapter)
  assert.equal(reqDetail.kind, 'req')
  if (reqDetail.kind === 'req') {
    assert.equal(reqDetail.reqId, req.reqId)
    assert.equal(reqDetail.testcases.length, req.tcCount)
    assert.equal(reqDetail.casesTotal, req.tcCount)
    assert.equal(reqDetail.statusLabel.length > 0, true)
    assert.equal(reqDetail.path[reqDetail.path.length - 1].id, `reqgroup:${req.subId}`)
    assert.ok(JSON.stringify(reqDetail).length < 1024 * 1024)
  }

  const tcRow = raw.tcRows.find((r) => r.parent_tree_id === ac.fullId) ?? raw.tcRows[0]
  const tcDetail = model.detail(`tc:${tcRow.case_id}`, adapter)
  assert.equal(tcDetail.kind, 'tc')
  if (tcDetail.kind === 'tc') {
    assert.equal(tcDetail.caseId, tcRow.case_id)
    assert.equal(tcDetail.title, tcRow.title)
    assert.ok(tcDetail.steps.length >= 1, '用例详情应包含步骤')
    assert.ok(tcDetail.steps.some((s) => s.action.length > 0))
    assert.ok(tcDetail.expected.functional.length > 0 || tcDetail.expected.ui.length > 0 || tcDetail.preconditions.length > 0)
    assert.equal(tcDetail.priority, tcRow.priority)
    assert.equal(tcDetail.path[tcDetail.path.length - 1].id, tcRow.parent_tree_id)
    // 关联需求已改为 {id,title} 结构
    for (const r of tcDetail.reqIds) {
      assert.ok(typeof r.id === 'string' && r.id.length > 0, 'reqIds 条目应有 id')
      assert.ok(typeof r.title === 'string' && r.title.length > 0, 'reqIds 条目应有非空 title')
    }
    assert.ok(JSON.stringify(tcDetail).length < 1024 * 1024)
  }

  const tpRows = adapter.testpointsByAc(ac.fullId)
  assert.ok(tpRows.length > 0)
  const tpDetail = model.detail(`tp:${tpRows[0].tp_id}`, adapter)
  assert.equal(tpDetail.kind, 'tp')
  if (tpDetail.kind === 'tp') {
    assert.equal(tpDetail.tpId, tpRows[0].tp_id)
    assert.equal(tpDetail.acId, ac.fullId)
    assert.equal(tpDetail.path[tpDetail.path.length - 1].kind, 'tpgroup')
  }

  const tpGroupDetail = model.detail(`tpgroup:${ac.fullId}`, adapter)
  assert.equal(tpGroupDetail.kind, 'tpgroup')
  if (tpGroupDetail.kind === 'tpgroup') {
    assert.equal(tpGroupDetail.total, tpRows.length)
    assert.equal(tpGroupDetail.items.length, tpRows.length)
    assert.equal(tpGroupDetail.path[tpGroupDetail.path.length - 1].id, ac.fullId)
  }

  const moduleDetail = model.detail(model.modules[0].id, adapter)
  assert.equal(moduleDetail.kind, 'module')
  const subDetail = model.detail(model.modules[0].submodules[0].id, adapter)
  assert.equal(subDetail.kind, 'submodule')
  const rgDetail = model.detail(`reqgroup:${req.subId!}`, adapter)
  assert.equal(rgDetail.kind, 'reqgroup')
})

test('错误处理：未知节点 / 空 id 返回结构化错误信息', async () => {
  const { model, adapter } = await loadReal()
  expectModelError(() => model.detail('not-a-real-node', adapter), 'not_found')
  expectModelError(() => model.childrenOf('not-a-real-node', adapter), 'not_found')
  expectModelError(() => model.detail('SPEC-NOPE/AC-1', adapter), 'not_found')
  try {
    model.detail('REQ-NOPE-999', adapter)
    assert.ok(false)
  } catch (err) {
    assert.ok(err instanceof ModelError)
    const info: ErrorInfo = err.errorInfo
    assert.equal(info.code, 'not_found')
    assert.ok(info.message.includes('REQ-NOPE-999'))
  }
})

test('统计：数量、tier/通道/优先级/执行方式分布、覆盖率和模块汇总自洽', async () => {
  const { raw, model } = await loadReal()
  const stats = model.statsData(dbStub)
  const sum = (arr: { count: number }[]) => arr.reduce((n, x) => n + x.count, 0)
  assert.equal(stats.db.path, DEFAULT_DB_PATH)
  assert.equal(stats.counts.specs, model.specs.length)
  assert.equal(stats.counts.frs, model.specs.reduce((n, s) => n + s.counts.frs, 0))
  assert.equal(stats.counts.acs, model.allAcs.length)
  assert.equal(stats.counts.reqs, raw.reqs.length)
  assert.equal(stats.counts.testcases, raw.tcRows.length)
  assert.equal(stats.counts.testpoints, raw.tpMounted.total)
  assert.equal(stats.counts.testcaseSpecMounted + stats.counts.testcaseReqMounted, stats.counts.testcases)
  assert.equal(stats.counts.testpointOnAc + stats.counts.testpointOnReq, stats.counts.testpoints)
  assert.equal(stats.counts.modules, model.modules.length)
  assert.equal(stats.counts.submodules, model.submoduleById.size)

  assert.equal(sum(stats.specStatus), stats.counts.specs)
  assert.equal(sum(stats.acTier), stats.counts.acs)
  assert.equal(sum(stats.acChannel), stats.counts.acs)
  assert.equal(sum(stats.tcPriority), stats.counts.testcases)
  assert.equal(sum(stats.tcExecution), stats.counts.testcases)
  assert.equal(sum(stats.tcStatus), stats.counts.testcases)
  assert.deepEqual(stats.tcPriority.map((x) => x.key), ['P0', 'P1', 'P2', 'P3'])
  assert.equal(sum(stats.specGate), stats.counts.specs)

  assert.equal(stats.coverage.acTotal, stats.counts.acs)
  assert.ok(stats.coverage.acWithCases > 0 && stats.coverage.acWithCases <= stats.coverage.acTotal)
  assert.equal(stats.coverage.specsMapped + stats.coverage.specsUnmapped, stats.counts.specs)
  assert.equal(stats.coverage.reqsMapped + stats.coverage.reqsUnmapped, stats.counts.reqs)
  assert.ok(stats.coverage.acCoveredPct > 0 && stats.coverage.acCoveredPct <= 100)
  assert.equal(stats.modules.length, model.modules.length)
  const modCaseSum = stats.modules.reduce((n, m) => n + m.cases, 0) + model.unmappedStats().cases
  assert.equal(modCaseSum, stats.counts.testcases, '模块汇总用例数应等于全部用例数')
  const modSpecSum = stats.modules.reduce((n, m) => n + m.specs, 0) + model.unmappedSpecs.length
  assert.equal(modSpecSum, stats.counts.specs)
})
