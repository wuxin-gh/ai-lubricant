// 面板单测：用 orca/testing 挂载组件面板。
// 首屏快照是异步的，测试里用 worker 的推送事件 `studio.snapshot` 直接把状态喂给面板，
// 这样断言是确定的，不依赖 mount 内部何时冲刷首屏请求。
import { assert, mockHost, mount, test } from 'orca/testing'
import * as panel from './panel'
import type { AccessInfo, Snapshot } from './protocol'

function snapshot(overrides: Partial<Snapshot> = {}): Snapshot {
  return {
    account: { hasToken: true, owner: 'alice', nickname: 'Alice', error: '' },
    settings: {
      refreshIntervalSec: 600,
      autoWake: true,
      wakeCooldownSec: 600,
      allowPublic: false,
      defaultTemplate: 'orca',
      defaultVisibility: 'protected',
      orcaRuntimeUrl: '',
      orcaRuntimeVersion: '',
      orcaRuntimeSha256: '',
      ttydUrl: ''
    },
    templates: [
      { id: 'orca', name: 'Orca 远端服务器', summary: 'orcad', details: ['数据目录在 /mnt/workspace/orca-data'] },
      { id: 'ttyd', name: '网页终端', summary: 'ttyd', details: [] }
    ],
    error: '',
    fetchedAt: 1,
    studios: [
      {
        owner: 'alice',
        name: 'orca-orca-1',
        displayName: '测试远端',
        status: 'Running',
        statusLabel: '运行中',
        category: 'running',
        hardware: 'platform/2v-cpu-8g-mem',
        host: 'demo.modelscope.site',
        visibility: 'protected',
        sdkType: 'docker',
        lastModified: '',
        errorMessage: '',
        managed: true,
        template: 'orca',
        hasGatewayToken: true,
        pairingCode: '',
        job: null,
        note: ''
      }
    ],
    ...overrides
  }
}

const access: AccessInfo & { ok: boolean; message: string } = {
  ok: true,
  message: '',
  owner: 'alice',
  name: 'orca-orca-1',
  url: 'https://demo.modelscope.site/?token=abcdef0123456789',
  baseUrl: 'https://demo.modelscope.site',
  orcaUrl: 'https://demo.modelscope.site',
  token: 'abcdef0123456789',
  template: 'orca',
  pairingCode: null,
  pairingHint: '在容器的网页终端里执行：orca pair …',
  tokenSource: '插件本地账本',
  ttydPassword: ''
}

test('未连接：显示令牌输入；保存成功后列出创空间', async () => {
  let signedIn = false
  const host = mockHost({
    requests: {
      'studio.snapshot': () =>
        signedIn
          ? snapshot()
          : snapshot({ account: { hasToken: false, owner: '', nickname: '', error: '' }, studios: [] }),
      'studio.saveToken': () => {
        signedIn = true
        return { hasToken: true, owner: 'alice', nickname: 'Alice', error: '', ok: true, message: '已验证并保存：Alice' }
      }
    }
  })
  const view = await mount(panel, { host })
  await view.post('studio.snapshot', snapshot({ account: { hasToken: false, owner: '', nickname: '', error: '' }, studios: [] }))
  view.find({ text: /先连接 ModelScope/ })
  await view.type({ label: 'ModelScope 访问令牌' }, 'ms-token')
  await view.press({ text: '保存并验证' })
  await view.settled()
  view.find({ text: /测试远端/ })
  view.find({ text: /运行中/ })
  view.find({ text: /有网关令牌/ })
  assert.deepEqual(view.errors, [])
  assert.deepEqual(view.refusals, [])
  await view.unmount()
})

test('访问信息：令牌默认遮住，点「显示」才出现', async () => {
  // 运行中的卡片主按钮是「打开」→ 点它进访问信息页（运行中不再单列「访问信息」按钮）。
  const host = mockHost({
    requests: {
      'studio.snapshot': () => snapshot(),
      'studio.access': () => access
    }
  })
  const view = await mount(panel, { host })
  await view.post('studio.snapshot', snapshot())
  view.find({ text: /测试远端/ })
  await view.press({ text: '打开' })
  await view.settled()
  view.find({ text: /https:\/\/demo\.modelscope\.site/ })
  // 默认遮住：页面上找不到明文令牌。
  assert.equal(view.find({ text: 'abcdef0123456789' }), null)
  await view.press({ text: '显示' })
  view.find({ text: /abcdef0123456789/ })
  view.find({ text: /orca pair/ })
  assert.deepEqual(view.errors, [])
  await view.unmount()
})

function rowWith(overrides: Partial<Snapshot['studios'][number]>): Snapshot['studios'][number] {
  return { ...snapshot().studios[0], ...overrides }
}

test('卡片按钮按状态自适应：运行中 = 打开/重新部署/停止，休眠 = 唤醒，构建中 = 禁用+进度', async () => {
  const host = mockHost({
    requests: {
      'studio.snapshot': () =>
        snapshot({
          studios: [
            rowWith({ status: 'Running', statusLabel: '运行中', category: 'running' }),
            rowWith({ name: 'orca-orca-sleep', displayName: '休眠空间', status: 'Sleeping', statusLabel: '休眠中', category: 'sleeping' }),
            rowWith({ name: 'orca-orca-build', displayName: '构建空间', status: 'Building', statusLabel: '构建中', category: 'in_flight', job: { owner: 'alice', repoName: 'orca-orca-build', kind: 'deploy', startedAt: 1, step: '等待容器就绪' } })
          ]
        })
    }
  })
  const view = await mount(panel, { host })
  await view.post('studio.snapshot', snapshot({
    studios: [
      rowWith({ status: 'Running', statusLabel: '运行中', category: 'running' }),
      rowWith({ name: 'orca-orca-sleep', displayName: '休眠空间', status: 'Sleeping', statusLabel: '休眠中', category: 'sleeping' }),
      rowWith({ name: 'orca-orca-build', displayName: '构建空间', status: 'Building', statusLabel: '构建中', category: 'in_flight', job: { owner: 'alice', repoName: 'orca-orca-build', kind: 'deploy', startedAt: 1, step: '等待容器就绪' } })
    ]
  }))
  view.find({ text: /测试远端/ })
  // 运行中的卡片有「打开」，不再出现「唤醒」。
  assert.ok(view.find({ text: '打开' }), 'running card should show 打开')
  assert.ok(view.find({ text: /运行中/ }), 'status badge should render')
  // 至少一个「唤醒」（休眠卡片）。
  assert.ok(view.findAll({ text: '唤醒' }).length >= 1, 'sleeping card should show 唤醒')
  // 构建卡片显示进度并给出禁用的主按钮（树里带 disabled）。
  view.find({ text: /等待容器就绪/ })
  const tree = JSON.stringify(view.tree())
  assert.ok(tree.includes('"disabled":true'), 'in-flight card should have a disabled button')
  assert.deepEqual(view.errors, [])
  await view.unmount()
})

test('both 模板的「打开」用 shell.openExternal 打开带令牌地址', async () => {
  const host = mockHost({
    requests: {
      'studio.snapshot': () =>
        snapshot({
          studios: [
            rowWith({ name: 'orca-both-1', displayName: '双模空间', template: 'both', status: 'Running', statusLabel: '运行中', category: 'running' })
          ]
        }),
      'studio.access': () => ({
        ...access,
        name: 'orca-both-1',
        template: 'both' as const,
        orcaUrl: 'https://demo.modelscope.site/orca',
        pairingHint: '在运行日志里取 orca://pair…',
        ttydPassword: 'p'.repeat(24)
      })
    }
  })
  const view = await mount(panel, { host })
  await view.post('studio.snapshot', snapshot({
    studios: [
      rowWith({ name: 'orca-both-1', displayName: '双模空间', template: 'both', status: 'Running', statusLabel: '运行中', category: 'running' })
    ]
  }))
  view.find({ text: /双模空间/ })
  await view.press({ text: '打开' })
  await view.settled()
  const opened = view.host.callsOf('shell.openExternal')
  assert.equal(opened.length, 1)
  assert.match(String((opened[0] as { url: string }).url), /^https:\/\/demo\.modelscope\.site\/\?token=abcdef0123456789$/)
  assert.deepEqual(view.errors, [])
  await view.unmount()
})

test('orca 模板的「打开」不开浏览器（orcad 无 web client），而是进访问信息并显示配对链接', async () => {
  const host = mockHost({
    requests: {
      'studio.snapshot': () =>
        snapshot({
          studios: [
            rowWith({ name: 'orca-orca-1', displayName: '远端空间', template: 'orca', status: 'Running', statusLabel: '运行中', category: 'running', pairingCode: 'orca://pair?code=abc' })
          ]
        }),
      'studio.access': () => ({
        ...access,
        name: 'orca-orca-1',
        pairingCode: 'orca://pair?code=abc',
        pairingHint: '已从运行日志取到配对链接（见下方）。'
      })
    }
  })
  const view = await mount(panel, { host })
  await view.post('studio.snapshot', snapshot({
    studios: [
      rowWith({ name: 'orca-orca-1', displayName: '远端空间', template: 'orca', status: 'Running', statusLabel: '运行中', category: 'running', pairingCode: 'orca://pair?code=abc' })
    ]
  }))
  view.find({ text: /远端空间/ })
  // 卡片上直接显示配对链接（不用去翻日志）。
  view.find({ text: /orca:\/\/pair\?code=abc/ })
  await view.press({ text: '打开' })
  await view.settled()
  // 没有调用 shell.openExternal。
  assert.equal(view.host.callsOf('shell.openExternal').length, 0)
  // 进了访问信息页，能看到配对链接与提示。
  view.find({ text: /访问信息/ })
  view.find({ text: /orca:\/\/pair\?code=abc/ })
  assert.deepEqual(view.errors, [])
  await view.unmount()
})

test('ttyd 模板的「打开」用 shell.openExternal 打开带令牌地址', async () => {
  const host = mockHost({
    requests: {
      'studio.snapshot': () =>
        snapshot({
          studios: [
            rowWith({ name: 'orca-ttyd-1', displayName: '终端空间', template: 'ttyd', status: 'Running', statusLabel: '运行中', category: 'running' })
          ]
        }),
      'studio.access': () => ({ ...access, name: 'orca-ttyd-1', template: 'ttyd' as const, pairingHint: '', pairingCode: null })
    }
  })
  const view = await mount(panel, { host })
  await view.post('studio.snapshot', snapshot({
    studios: [
      rowWith({ name: 'orca-ttyd-1', displayName: '终端空间', template: 'ttyd', status: 'Running', statusLabel: '运行中', category: 'running' })
    ]
  }))
  view.find({ text: /终端空间/ })
  await view.press({ text: '打开' })
  await view.settled()
  const opened = view.host.callsOf('shell.openExternal')
  assert.equal(opened.length, 1)
  assert.match(String((opened[0] as { url: string }).url), /^https:\/\/demo\.modelscope\.site\/\?token=abcdef0123456789$/)
  assert.deepEqual(view.errors, [])
  await view.unmount()
})

test('复制三级兜底：剪贴板 API → execCommand → 手动（不静默失败）', async () => {
  const { copyText } = await import('./panel')
  let written = ''
  // 1) 现代剪贴板 API 可用：直接成功。
  assert.equal(await copyText('abc', { clipboard: { writeText: async (t) => { written = t } }, execCommand: () => false }), 'clipboard')
  assert.equal(written, 'abc')
  // 2) 剪贴板 API 抛错（权限/非安全上下文）→ execCommand。
  let viaExec = ''
  assert.equal(
    await copyText('配对链接', {
      clipboard: { writeText: async () => { throw new Error('NotAllowedError') } },
      execCommand: (t) => { viaExec = t; return true }
    }),
    'execCommand'
  )
  assert.equal(viaExec, '配对链接')
  // 3) 剪贴板不存在、execCommand 也不可用 → manual（调用方展示可选文本）。
  assert.equal(await copyText('tok', {}), 'manual')
  assert.equal(await copyText('tok', { execCommand: () => false }), 'manual')
  // 空文本不装作成功。
  assert.equal(await copyText('', { clipboard: { writeText: async () => {} } }), 'manual')
})
