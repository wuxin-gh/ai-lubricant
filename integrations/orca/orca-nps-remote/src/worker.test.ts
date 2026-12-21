// worker 端到端（假 host）：把 worker.ts 的 activate(orca) 挂到 mockHost 上，验证：
// * 请求接线（snapshot / saveVkey / saveTunnel / health 等）；
// * vkey 只进 secrets，不进 storage；
// * 快照推送给面板；
// * deactivate 清理；
// * 无 vkey 时不会自动连公网 / 不会 spawn 真实进程（全部走 mock host，不触网）。
import { assert, mockHost, mountWorker, test } from 'orca/testing'
import * as main from './worker'
import { resolveOrcaCommand } from './worker'

test('worker：保存 vkey 进 secrets，不进 storage；snapshot 只报 hasVkey', async () => {
  const host = mockHost({ storage: {}, secrets: {} })
  const worker = await mountWorker(main, { host })
  const saved = await worker.request('nps.saveVkey', { vkey: 'MY-VKEY-SECRET' })
  assert.equal(saved.ok, true)
  assert.equal(saved.hasVkey, true)
  assert.equal(host.data().secrets['nps-client-vkey'], 'MY-VKEY-SECRET')
  // 普通 storage 里没有 vkey
  assert.equal(JSON.stringify(host.data().storage).includes('MY-VKEY-SECRET'), false)
  const snap = await worker.request('nps.snapshot', { probe: false })
  assert.equal(snap.hasVkey, true)
  assert.equal(JSON.stringify(snap).includes('MY-VKEY-SECRET'), false)
  assert.equal(JSON.stringify(worker.logs).includes('MY-VKEY-SECRET'), false)
  assert.deepEqual(worker.refusals, [])
  await worker.deactivate()
})

test('worker：没有 vkey 时启动 npc / 一键暴露都给出人话错误，不 spawn 进程', async () => {
  const host = mockHost({ storage: {}, secrets: {} })
  const worker = await mountWorker(main, { host })
  const started = await worker.request('nps.startNpc')
  assert.equal(started.ok, false)
  assert.match(started.message, /vkey/)
  const exposed = await worker.request('nps.exposeOrca', { serverPort: 17678 })
  assert.equal(exposed.ok, false)
  assert.match(exposed.message, /vkey/)
  // 没有生成配对链接（不会自动调 orca pair）
  const pairing = await worker.request('nps.generatePairing')
  assert.equal(pairing.ok, false)
  await worker.deactivate()
})

test('worker：隧道 CRUD 存 storage，端口冲突被拦截，快照带 remoteAddress', async () => {
  const host = mockHost({ storage: {}, secrets: {} })
  const worker = await mountWorker(main, { host })
  const a = await worker.request('nps.saveTunnel', { name: 'A', localHost: '127.0.0.1', localPort: 6768, serverPort: 17678 })
  assert.equal(a.ok, true)
  const conflict = await worker.request('nps.saveTunnel', { name: 'B', localHost: '127.0.0.1', localPort: 3444, serverPort: 17678 })
  assert.equal(conflict.ok, false)
  const snap = await worker.request('nps.snapshot', { probe: false })
  assert.equal(snap.tunnels.length, 1)
  assert.equal(snap.tunnels[0].remoteAddress, 'xxx.21497624.xyz:17678')
  assert.equal(snap.settings.npsDomain, 'xxx.21497624.xyz')
  await worker.deactivate()
})

test('worker：health 返回诊断字段；面板事件推送', async () => {
  const host = mockHost({ storage: {}, secrets: {} })
  const worker = await mountWorker(main, { host })
  const health = await worker.request('nps.health')
  assert.equal(health.ok, true)
  assert.equal(health.hasVkey, false)
  assert.equal(typeof health.npcBinaryExists, 'boolean')
  // 保存 vkey 触发 onChange → 延迟推送 nps.snapshot（等一小会儿）
  await worker.request('nps.saveVkey', { vkey: 'VKEY-XYZ' })
  await new Promise((resolve) => setTimeout(resolve, 400))
  assert.equal(worker.posts.some((post) => post.event === 'nps.snapshot'), true)
  await worker.deactivate()
})

test('worker：设置项（域名 / bridge 端口）从 orca.settings 读，快照如实反映', async () => {
  const host = mockHost({
    storage: {},
    secrets: {},
    settings: { npsDomain: 'other.example.com', bridgePort: 9000 }
  })
  const worker = await mountWorker(main, { host })
  const snap = await worker.request('nps.snapshot', { probe: false })
  assert.equal(snap.settings.npsDomain, 'other.example.com')
  assert.equal(snap.settings.bridgePort, 9000)
  // 未设隧道时远程地址为空；建一条后 remoteAddress 用新域名
  await worker.request('nps.saveTunnel', { name: 'A', localHost: '127.0.0.1', localPort: 6768, serverPort: 17678 })
  const snap2 = await worker.request('nps.snapshot', { probe: false })
  assert.equal(snap2.tunnels[0].remoteAddress, 'other.example.com:17678')
  await worker.deactivate()
})



test('worker：快照带 legacyNpc；导入指向不存在路径时给出人话错误且不写 vkey（不读真实 DSH 配置）', async () => {
  const host = mockHost({
    storage: {},
    secrets: {},
    settings: { legacyConfigPath: '/nonexistent/orca-nps-test/config.json' }
  })
  const worker = await mountWorker(main, { host })
  const snap = await worker.request('nps.snapshot', { probe: false })
  assert.equal(typeof snap.legacyNpc.present, 'boolean')
  assert.equal(Array.isArray(snap.legacyNpc.pids), true)
  const imported = await worker.request('nps.importLegacy')
  assert.equal(imported.ok, false)
  assert.match(imported.message, /文件不存在/)
  assert.equal(imported.vkeySaved, false)
  assert.deepEqual(host.data().secrets, {})
  assert.equal(JSON.stringify(host.data().storage).includes('vkey'), false)
  assert.deepEqual(worker.refusals, [])
  await worker.deactivate()
})

test('orca CLI 解析优先级：显式设置 > ORCA_CLI_COMMAND > orca', () => {
  const settings = {
    npsDomain: 'demo.example.com',
    bridgePort: 8024,
    npcPath: '/fake/bin/npc',
    orcaLocalPort: 6768,
    orcaBinary: '',
    legacyConfigPath: '/fake/dsh/config.json'
  }
  assert.equal(resolveOrcaCommand(settings, { ORCA_CLI_COMMAND: '/env/orca' }), '/env/orca')
  assert.equal(resolveOrcaCommand({ ...settings, orcaBinary: '/explicit/orca' }, { ORCA_CLI_COMMAND: '/env/orca' }), '/explicit/orca')
  assert.equal(resolveOrcaCommand(settings, {}), 'orca')
})

test('worker：快捷入口 CRUD 存 storage；快照只给 origin；按需取 URL；拒绝凭据链接', async () => {
  const host = mockHost({ storage: {}, secrets: {} })
  const worker = await mountWorker(main, { host })
  const saved = await worker.request('nps.saveShortcut', {
    title: 'DSH 控制台',
    url: 'https://dsh.example.com/panel',
    description: '旧入口'
  })
  assert.equal(saved.ok, true, saved.message)
  const bad = await worker.request('nps.saveShortcut', { title: '坏', url: 'https://example.com/?token=SECRET123' })
  assert.equal(bad.ok, false)
  assert.equal(JSON.stringify(host.data().storage).includes('SECRET123'), false)

  const snap = await worker.request('nps.snapshot', { probe: false })
  assert.equal(snap.shortcuts.length, 1)
  assert.equal(snap.shortcuts[0].origin, 'https://dsh.example.com')
  assert.equal(JSON.stringify(snap).includes('/panel'), false)
  assert.deepEqual(snap.capabilities, { httpApiHost: false, dynamicQrImage: false, externalOpen: true })

  const stored = host.data().storage['nps.shortcuts'] as Array<{ id: string }>
  const id = stored[0].id
  const full = await worker.request('nps.getShortcutUrl', { id })
  assert.equal(full.ok, true)
  assert.equal(full.url, 'https://dsh.example.com/panel')

  const toggled = await worker.request('nps.toggleShortcut', { id, enabled: false })
  assert.equal(toggled.ok, true)
  const blocked = await worker.request('nps.getShortcutUrl', { id })
  assert.equal(blocked.ok, false)

  const deleted = await worker.request('nps.deleteShortcut', { id })
  assert.equal(deleted.ok, true)
  const snap2 = await worker.request('nps.snapshot', { probe: false })
  assert.equal(snap2.shortcuts.length, 0)
  assert.deepEqual(worker.refusals, [])
  await worker.deactivate()
})

test('worker：手机连接预览与设备查询接线（无隧道/坏 CLI 路径时给出人话错误，不触发真实 CLI 配对）', async () => {
  const host = mockHost({
    storage: {},
    secrets: {},
    settings: { orcaBinary: '/nonexistent/orca-cli-test-binary' }
  })
  const worker = await mountWorker(main, { host })
  const preview = await worker.request('nps.orcaConnectPreview')
  assert.equal(preview.ok, false)
  assert.equal(preview.scope, 'runtime')
  assert.match(preview.appHint, /Web 客户端/)

  const devices = await worker.request('nps.orcaDevices')
  assert.equal(devices.ok, false)
  assert.deepEqual(devices.devices, [])
  assert.match(devices.revokeHint, /orca pair revoke/)
  assert.deepEqual(worker.refusals, [])
  await worker.deactivate()
})
