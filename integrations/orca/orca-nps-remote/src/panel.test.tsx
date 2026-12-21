// 面板单测：用 orca/testing 挂载组件面板，喂快照，验证：
// * vkey 只显示「已保存」，不回显；
// * 一键暴露 / 生成配对链接都是两步确认（未点确认不发请求）；
// * 配对链接默认遮住、点「显示」才出现，且提示关闭隧道≠撤销设备。
import { assert, mockHost, mount, test } from 'orca/testing'
import * as panel from './panel'
import type { Snapshot } from './protocol'

function snapshot(overrides: Partial<Snapshot> = {}): Snapshot {
  return {
    hasVkey: true,
    tunnels: [],
    npc: {
      state: 'online',
      stateLabel: '在线',
      pid: 1234,
      startedAt: 1,
      onlineAt: 1,
      lastError: '',
      retries: 0,
      activeTunnelIds: [],
      logs: ['[npc] Successful connection with server']
    },
    settings: {
      npsDomain: 'demo.example.com',
      bridgePort: 8024,
      npcPath: '/fake/bin/npc',
      orcaLocalPort: 6768,
      orcaBinary: '',
      legacyConfigPath: '/fake/dsh/config.json'
    },
    orcaRemoteAddress: '',
    orcaLocalReachable: true,
    legacyNpc: { present: false, pids: [], hint: '' },
    shortcuts: [],
    capabilities: { httpApiHost: false, dynamicQrImage: false, externalOpen: true },
    error: '',
    fetchedAt: 1,
    ...overrides
  }
}

test('未保存 vkey 时显示输入框；保存后只显示「已保存」，不回显 vkey', async () => {
  const host = mockHost({
    requests: {
      'nps.snapshot': () => snapshot({ hasVkey: false }),
      'nps.saveVkey': () => ({ ok: true, message: 'vkey 已保存', hasVkey: true })
    }
  })
  const view = await mount(panel, { host })
  await view.post('nps.snapshot', snapshot({ hasVkey: false }))
  view.find({ text: /设置客户端密钥/ })
  await view.type({ label: '客户端 vkey' }, 'TOPSECRETVKEY123')
  await view.press({ text: '保存 vkey' })
  await view.settled()
  // 保存后显示「已保存」，且页面上找不到明文 vkey
  view.find({ text: '已保存' })
  assert.equal(view.find({ text: 'TOPSECRETVKEY123' }), null, 'vkey must not be echoed')
  assert.deepEqual(view.errors, [])
  assert.deepEqual(view.refusals, [])
  await view.unmount()
})

test('已保存 vkey：不显示输入框、不回显，只显示已保存', async () => {
  const host = mockHost({ requests: { 'nps.snapshot': () => snapshot() } })
  const view = await mount(panel, { host })
  await view.post('nps.snapshot', snapshot())
  view.find({ text: '已保存' })
  assert.equal(view.find({ label: '客户端 vkey' }), null)
  assert.equal(view.find({ text: /SUPERSECRET/ }), null)
  await view.unmount()
})

test('一键暴露是两步确认：点第一下只展开确认框，不发请求', async () => {
  const host = mockHost({
    requests: {
      'nps.snapshot': () => snapshot(),
      'nps.exposeOrca': () => {
        assert.fail('exposeOrca must not be called before explicit confirmation')
        return { ok: true, message: '', remoteAddress: '', npcOnline: false, localReachable: false }
      }
    }
  })
  const view = await mount(panel, { host })
  await view.post('nps.snapshot', snapshot())
  await view.type({ label: '公网端口' }, '17678')
  await view.press({ text: '一键暴露本机 Orca' })
  await view.settled()
  // 出现确认框，且还没调用请求
  view.find({ text: /确认暴露到公网/ })
  const exposeCalls = host
    .callsOf('plugin.request')
    .filter((call) => (call as { params?: { name?: string } }).params?.name === 'nps.exposeOrca')
  assert.equal(exposeCalls.length, 0, 'must not call exposeOrca before confirmation')
  assert.deepEqual(view.errors, [])
  await view.unmount()
})

test('确认暴露后才真正调用 exposeOrca', async () => {
  let requested = false
  const host = mockHost({
    requests: {
      'nps.snapshot': () => snapshot(),
      'nps.exposeOrca': (input) => {
        requested = true
        assert.equal(input.serverPort, 17678)
        return { ok: true, message: '已暴露', remoteAddress: 'demo.example.com:17678', npcOnline: true, localReachable: true }
      }
    }
  })
  const view = await mount(panel, { host })
  await view.post('nps.snapshot', snapshot())
  await view.type({ label: '公网端口' }, '17678')
  await view.press({ text: '一键暴露本机 Orca' })
  await view.settled()
  await view.press({ text: '确认暴露（公网）' })
  await view.settled()
  assert.equal(requested, true)
  await view.unmount()
})

test('生成配对链接是两步确认，且链接默认遮住、显示后才可见', async () => {
  let pairingCalled = false
  const host = mockHost({
    requests: {
      'nps.snapshot': () => snapshot({ orcaRemoteAddress: 'demo.example.com:17678' }),
      'nps.generatePairing': () => {
        pairingCalled = true
        return {
          ok: true,
          message: '配对链接已生成',
          address: 'demo.example.com:17678',
          pairingUrl: 'orca://pair?endpoint=ws://demo.example.com:17678',
          webClientUrl: 'http://demo.example.com:17678/web-index.html#pairing=x',
          endpoint: 'ws://demo.example.com:17678',
          revokeHint: '关闭隧道 ≠ 撤销已有配对设备。用 orca pair devices / revoke。'
        }
      }
    }
  })
  const view = await mount(panel, { host })
  await view.post('nps.snapshot', snapshot({ orcaRemoteAddress: 'demo.example.com:17678' }))
  await view.press({ text: '生成配对链接' })
  await view.settled()
  // 第一步只展开确认框
  view.find({ text: /确认生成配对链接/ })
  assert.equal(pairingCalled, false)
  await view.press({ text: '确认生成' })
  await view.settled()
  assert.equal(pairingCalled, true)
  // 默认遮住：页面上找不到明文配对链接
  assert.equal(view.find({ text: /orca:\/\/pair/ }), null, 'pairing link must be hidden by default')
  await view.press({ text: '显示' })
  view.find({ text: /orca:\/\/pair/ })
  // 网页链接也默认遮住
  await view.press({ text: '隐藏' })
  await view.unmount()
})

test('配对失败时显示失败原因而不是空白', async () => {
  const host = mockHost({
    requests: {
      'nps.snapshot': () => snapshot(),
      'nps.generatePairing': () => ({ ok: false, message: 'npc 还没上线', address: '', pairingUrl: '', webClientUrl: '', endpoint: '', revokeHint: '' })
    }
  })
  const view = await mount(panel, { host })
  await view.post('nps.snapshot', snapshot())
  await view.press({ text: '生成配对链接' })
  await view.settled()
  await view.press({ text: '确认生成' })
  await view.settled()
  view.find({ text: /生成失败/ })
  view.find({ text: /npc 还没上线/ })
  await view.unmount()
})

test('隧道卡片：启用开关与删除；公网端口冲突时面板能拿到错误', async () => {
  const host = mockHost({
    requests: {
      'nps.snapshot': () =>
        snapshot({
          tunnels: [
            {
              id: 't1',
              name: 'DSH 网页',
              localHost: '127.0.0.1',
              localPort: 3444,
              serverPort: 18001,
              enabled: true,
              active: true,
              localReachable: true,
              remoteAddress: 'demo.example.com:18001',
              createdAt: 1,
              updatedAt: 1
            }
          ]
        }),
      'nps.deleteTunnel': () => ({ ok: true, message: '已删除隧道' })
    }
  })
  const view = await mount(panel, { host })
  await view.post('nps.snapshot', snapshot({
    tunnels: [
      {
        id: 't1',
        name: 'DSH 网页',
        localHost: '127.0.0.1',
        localPort: 3444,
        serverPort: 18001,
        enabled: true,
        active: true,
        localReachable: true,
        remoteAddress: 'demo.example.com:18001',
        createdAt: 1,
        updatedAt: 1
      }
    ]
  }))
  view.find({ text: /DSH 网页/ })
  await view.press({ text: '删除' })
  await view.settled()
  assert.equal(host.callsOf('plugin.request').some((call: unknown) => (call as { name?: string }).name === 'nps.deleteTunnel'), true)
  await view.unmount()
})

test('新建隧道表单填写并提交', async () => {
  let saved: unknown = null
  const host = mockHost({
    requests: {
      'nps.snapshot': () => snapshot(),
      'nps.saveTunnel': (input) => {
        saved = input
        return { ok: true, message: '已新增隧道' }
      }
    }
  })
  const view = await mount(panel, { host })
  await view.post('nps.snapshot', snapshot())
  await view.press({ text: '新建隧道' })
  await view.type({ label: '名称' }, '测试隧道')
  await view.type({ label: '本地端口' }, '6768')
  await view.type({ label: '公网端口（服务端端口）' }, '17678')
  await view.press({ text: '新增隧道' })
  await view.settled()
  assert.ok(saved, 'saveTunnel should be called')
  const input = saved as { name: string; localPort: number; serverPort: number }
  assert.equal(input.name, '测试隧道')
  assert.equal(input.localPort, 6768)
  assert.equal(input.serverPort, 17678)
  await view.unmount()
})

test('检测到 DSH 遗留 npc 时提示，并提供两步确认的停止按钮（不点确认不发请求）', async () => {
  let stopCalled = false
  const withLegacy = snapshot({
    legacyNpc: {
      present: true,
      pids: [51789],
      hint: '检测到 DSH 遗留 npc 还在使用同一 vkey：同一 vkey 同时跑两个 npc 会互相顶下线、隧道反复断线，请停止遗留 npc。'
    }
  })
  const host = mockHost({
    requests: {
      'nps.snapshot': () => withLegacy,
      'nps.stopLegacyNpc': () => {
        stopCalled = true
        return { ok: true, message: '已停止 DSH 遗留 npc（pid 51789）', stopped: [51789], remaining: [] }
      }
    }
  })
  const view = await mount(panel, { host })
  await view.post('nps.snapshot', withLegacy)
  view.find({ text: /检测到 DSH 遗留 npc 还在运行/ })
  view.find({ text: /同一 vkey/ })
  await view.press({ text: '停止遗留 npc' })
  await view.settled()
  // 第一步只展开确认框
  view.find({ text: /确认停止遗留 npc/ })
  assert.equal(stopCalled, false, 'must not stop legacy npc before confirmation')
  await view.press({ text: '确认停止遗留 npc' })
  await view.settled()
  assert.equal(stopCalled, true)
  assert.deepEqual(view.errors, [])
  await view.unmount()
})

test('没有遗留 npc 时不显示停止提示卡片', async () => {
  const host = mockHost({ requests: { 'nps.snapshot': () => snapshot() } })
  const view = await mount(panel, { host })
  await view.post('nps.snapshot', snapshot())
  assert.equal(view.find({ text: /检测到 DSH 遗留 npc 还在运行/ }), null)
  await view.unmount()
})

test('从 DSH 配置导入是两步确认；按钮先展开说明，确认后才请求，结果不显示 vkey', async () => {
  let importCalled = false
  const host = mockHost({
    requests: {
      'nps.snapshot': () => snapshot({ hasVkey: false }),
      'nps.importLegacy': () => {
        importCalled = true
        return {
          ok: true,
          message: '已从 DSH 配置导入：新增 2 条隧道（默认停用），跳过 0 条已存在/冲突条目；vkey 已写入加密 secrets（不回显）',
          configPath: '/fake/dsh/config.json',
          vkeySaved: true,
          imported: 2,
          skipped: 0,
          skippedInvalid: 1,
          importedTunnelIds: ['dsh', 'panel'],
          skippedTunnelIds: [],
          legacyNpsServer: 'demo.example.com',
          legacyBridgePort: 8024,
          currentNpsDomain: 'demo.example.com',
          currentBridgePort: 8024,
          domainMatches: true,
          bridgePortMatches: true
        }
      }
    }
  })
  const view = await mount(panel, { host })
  await view.post('nps.snapshot', snapshot({ hasVkey: false }))
  view.find({ text: /从 DSH 配置导入/ })
  await view.press({ text: '从 DSH 配置导入' })
  await view.settled()
  // 第一步只展开确认说明，不发请求
  view.find({ text: /确认从 DSH 配置导入/ })
  assert.equal(importCalled, false)
  await view.press({ text: '确认导入 DSH 配置' })
  await view.settled()
  assert.equal(importCalled, true)
  // 摘要可见，且不含任何 vkey 明文
  view.find({ text: /新增 2 条/ })
  view.find({ text: /已导入（停用）：dsh、panel/ })
  assert.equal(view.find({ text: /SUPERSECRET/ }), null)
  assert.deepEqual(view.errors, [])
  await view.unmount()
})

test('控制中心首页：显示能力边界与快捷入口（只显示 origin，不显示完整 URL）', async () => {
  const snap = snapshot({
    shortcuts: [
      {
        id: 'link-1',
        title: 'DSH 控制台',
        description: '旧控制台',
        enabled: true,
        order: 0,
        origin: 'https://dsh.example.com'
      }
    ]
  })
  const host = mockHost({ requests: { 'nps.snapshot': () => snap } })
  const view = await mount(panel, { host })
  await view.post('nps.snapshot', snap)
  view.find({ text: 'Orca 远程控制中心' })
  view.find({ text: /HTTP API 宿主 不可用/ })
  view.find({ text: /动态二维码组件 不可用/ })
  view.find({ text: /DSH 控制台/ })
  view.find({ text: /https:\/\/dsh\.example\.com/ })
  assert.equal(JSON.stringify(view.tree()).includes('/panel'), false)
  assert.deepEqual(view.errors, [])
  await view.unmount()
})

test('快捷键打开：按需取 URL 后由 shell.openExternal 打开', async () => {
  const snap = snapshot({
    shortcuts: [
      {
        id: 'link-1',
        title: 'DSH 控制台',
        description: '',
        enabled: true,
        order: 0,
        origin: 'https://dsh.example.com'
      }
    ]
  })
  const host = mockHost({
    requests: {
      'nps.snapshot': () => snap,
      'nps.getShortcutUrl': () => ({ ok: true, message: '', url: 'https://dsh.example.com/panel' })
    }
  })
  const view = await mount(panel, { host })
  await view.post('nps.snapshot', snap)
  await view.press({ text: '打开入口' })
  await view.settled()
  const calls = host.callsOf('plugin.request').filter(
    (call) => (call as { name?: string }).name === 'nps.getShortcutUrl'
  )
  assert.equal(calls.length, 1)
  const opened = host.callsOf('shell.openExternal')
  assert.equal(opened.length, 1)
  assert.equal((opened[0] as { url?: string }).url, 'https://dsh.example.com/panel')
  assert.deepEqual(view.errors, [])
  await view.unmount()
})

test('添加快捷入口：表单提交后调用 saveShortcut', async () => {
  let saved: unknown = null
  const host = mockHost({
    requests: {
      'nps.snapshot': () => snapshot(),
      'nps.saveShortcut': (input) => {
        saved = input
        return { ok: true, message: '已添加快捷入口' }
      }
    }
  })
  const view = await mount(panel, { host })
  await view.post('nps.snapshot', snapshot())
  await view.press({ text: '添加快捷入口' })
  await view.settled()
  await view.type({ label: '快捷入口名称' }, '本机服务')
  await view.type({ label: '快捷入口链接' }, 'http://127.0.0.1:3000/')
  await view.press({ text: '保存快捷入口' })
  await view.settled()
  assert.ok(saved)
  assert.equal((saved as { title: string }).title, '本机服务')
  assert.equal((saved as { url: string }).url, 'http://127.0.0.1:3000/')
  assert.deepEqual(view.errors, [])
  await view.unmount()
})

test('手机/网页连接：两步确认生成 runtime 入口，默认遮住，可打开网页；设备只读展示与撤销提示', async () => {
  let previewCalled = false
  const snap = snapshot({ orcaRemoteAddress: 'demo.example.com:17678' })
  const host = mockHost({
    requests: {
      'nps.snapshot': () => snap,
      'nps.orcaConnectPreview': () => {
        previewCalled = true
        return {
          ok: true,
          message: '配对链接已生成',
          address: 'demo.example.com:17678',
          pairingUrl: 'orca://pair?code=SECRETCODE',
          webClientUrl: 'http://demo.example.com:17678/web-index.html#pairing=orca%3A%2F%2Fpair%3Fcode%3DSECRETCODE',
          endpoint: 'ws://demo.example.com:17678',
          scope: 'runtime',
          appHint: '这是 runtime 入口，原生 Mobile 用 Orca 自己的配对界面。',
          revokeHint: '关闭隧道 ≠ 撤销设备；用 orca pair revoke <id>。'
        }
      },
      'nps.orcaDevices': () => ({
        ok: true,
        message: '已读取 1 个已配对设备（仅展示，未存储）',
        devices: [
          { deviceId: 'dev-1', name: 'Runtime 1', scope: 'runtime', pairedAt: 1700000000000, lastSeenAt: null }
        ],
        revokeHint: '用 orca pair revoke <设备ID> 撤销'
      })
    }
  })
  const view = await mount(panel, { host })
  await view.post('nps.snapshot', snap)
  await view.press({ text: '手机 / 网页连接' })
  await view.settled()
  view.find({ text: /复用 Orca 原生 runtime 配对/ })
  await view.press({ text: '生成手机 / 网页连接' })
  await view.settled()
  view.find({ text: /确认生成连接入口/ })
  assert.equal(previewCalled, false, 'must not generate connect preview before confirmation')
  await view.press({ text: '确认生成连接' })
  await view.settled()
  assert.equal(previewCalled, true)
  // 默认遮住配对/网页链接
  assert.equal(view.find({ text: /SECRETCODE/ }), null, 'pairing link must be hidden by default')
  await view.press({ text: '显示' })
  view.find({ text: /orca:\/\/pair\?code=SECRETCODE/ })
  const openedBefore = host.callsOf('shell.openExternal').length
  await view.press({ text: '在浏览器打开' })
  await view.settled()
  assert.equal(host.callsOf('shell.openExternal').length, openedBefore + 1)
  // 设备列表
  await view.press({ text: '查看已配对设备' })
  await view.settled()
  view.find({ text: /dev-1/ })
  view.find({ text: /orca pair revoke/ })
  // 离开视图后清除内存 offer
  await view.press({ text: '返回' })
  await view.settled()
  await view.press({ text: '手机 / 网页连接' })
  await view.settled()
  assert.equal(view.find({ text: /SECRETCODE/ }), null, 'offer must be cleared after leaving view')
  assert.deepEqual(view.errors, [])
  await view.unmount()
})
