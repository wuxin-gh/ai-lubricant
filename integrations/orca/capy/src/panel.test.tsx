// `orca plugin test .` runs this in Node with the same runtime and checks Orca uses.
import { assert, mockHost, mount, test } from 'orca/testing'
import * as panel from './panel.tsx'

type Device = {
  id: string
  label: string
  deviceName: string
  deviceId: string
  orgId: string
  capability: string
  workspaceBase: string
  connected: boolean
  connectedAt: number | null
  attempts: number
  lastError: string
}

function device(overrides: Partial<Device>): Device {
  return {
    id: 'd1',
    label: '小号 A',
    deviceName: 'orca-dev',
    deviceId: 'device_a',
    orgId: 'org_1',
    capability: 'files',
    workspaceBase: '/tmp/capy-wt/小号 A',
    connected: false,
    connectedAt: null,
    attempts: 0,
    lastError: '',
    ...overrides,
  }
}

test('lists devices, selects one, and shows its activity', async () => {
  const list = [
    device({ id: 'd1', label: '小号 A', deviceId: 'device_a', attempts: 1, lastError: '设备令牌被 Capy 拒绝，请重新配对设备' }),
    device({ id: 'd2', label: '小号 B', deviceId: 'device_b', connected: true, connectedAt: 1797441600000, attempts: 1 }),
  ]
  const requests: Record<string, unknown> = {
    'capy.devices': () => ({ devices: list }),
    'capy.activity': (input: { id?: string } | undefined) => ({
      items: input?.id === 'd1'
        ? [{ handler: 'bash', command: 'pwd', ok: true, durationMs: 7, at: 2 }]
        : [],
    }),
  }
  const host = mockHost({ requests })
  const view = await mount(panel, { host })

  // Both account cards are listed; d1 shows its error, d2 is connected.
  assert.ok(view.find({ text: /小号 A/ }))
  assert.ok(view.find({ text: /小号 B/ }))
  assert.ok(view.find({ text: /设备令牌被 Capy 拒绝，请重新配对设备/ }))
  assert.ok(view.find({ text: /已连接/ }))

  // Each card has its own edit toggle; expand the first one (d1) and check its activity.
  await view.press({ text: '编辑' })
  assert.ok(view.find({ text: /bash · pwd/ }))

  // A worker post scoped to the open device (d1) lands in the list.
  await view.post('capy.activity', { deviceId: 'd1', item: { handler: 'write', ok: true, durationMs: 3, at: 3 } })
  assert.ok(view.find({ text: /write/ }))

  // A worker post for a different device is ignored while d1 is open.
  await view.post('capy.activity', { deviceId: 'd2', item: { handler: 'edit', ok: true, durationMs: 1, at: 4 } })
  assert.equal(view.find({ text: /edit/ }), null)

  assert.deepEqual(view.errors, [])
  assert.deepEqual(view.refusals, [])
  await view.unmount()
})

test('pairs a new device with a pasted login blob', async () => {
  let paired: unknown = null
  let devices: Device[] = []
  const host = mockHost({
    requests: {
      'capy.devices': () => ({ devices }),
      'capy.activity': () => ({ items: [] }),
      'capy.pair': (input) => {
        paired = input
        devices = [device({ id: 'new', label: '工作机', connected: true, connectedAt: 5, attempts: 1 })]
        return { device: devices[0] }
      },
    },
  })
  const view = await mount(panel, { host })

  await view.press({ text: '展开' })
  await view.type(view.find({ label: '显示标签（可选）' })!, '工作机')
  await view.type(view.find({ label: 'Capy 登录串' })!, 'curl https://api.capy.ai/app/me -H "cookie: __client=abc"')
  await view.press({ text: '配对并连接' })

  assert.deepEqual(paired, {
    kind: 'login',
    token: 'curl https://api.capy.ai/app/me -H "cookie: __client=abc"',
    label: '工作机',
  })
  assert.ok(view.find({ text: /工作机/ }))

  assert.deepEqual(view.errors, [])
  await view.unmount()
})

test('shows the pairing failure returned by the worker', async () => {
  const host = mockHost({
    requests: {
      'capy.devices': () => ({ devices: [] }),
      'capy.activity': () => ({ items: [] }),
      'capy.pair': () => {
        throw new Error('Cookie 缺少 __client')
      },
    },
  })
  const view = await mount(panel, { host })

  await view.press({ text: '展开' })
  await view.type(view.find({ label: 'Capy 登录串' })!, 'whatever')
  await view.press({ text: '配对并连接' })
  const callout = view.find({ type: 'Callout' })
  assert.ok(callout)
  assert.match(callout!.text, /Cookie 缺少 __client/)

  assert.deepEqual(view.errors, [])
  await view.unmount()
})

test('can remove the selected device', async () => {
  let removed: string | null = null
  let list = [device({ id: 'd1', label: '小号 A' })]
  const host = mockHost({
    requests: {
      'capy.devices': () => ({ devices: list }),
      'capy.activity': () => ({ items: [] }),
      'capy.unpair': (input) => {
        removed = input.id
        list = []
        return { ok: true }
      },
    },
  })
  const view = await mount(panel, { host })

  await view.press({ text: '断开并删除' })
  assert.equal(removed, 'd1')
  assert.ok(view.find({ text: /还没有账号/ }))

  assert.deepEqual(view.errors, [])
  await view.unmount()
})

test('shows session bindings (sessionId <-> jam <-> workspace)', async () => {
  const list = [device({ id: 'd1', label: '小号 A', connected: true, connectedAt: 5, attempts: 1 })]
  const host = mockHost({
    requests: {
      'capy.devices': () => ({ devices: list }),
      'capy.activity': () => ({ items: [] }),
      'capy.sessions': () => ({
        sessions: [
          { sessionId: 'capy-1-ab12cd34', threadId: 'jam_0NZY20G5F', cwd: '/Users/me/proj-a', model: 'particle/particle-1', historyLength: 6, updatedAt: 1797441700000 },
          { sessionId: 'capy-2-ef56gh78', threadId: null, cwd: '/Users/me/proj-b', model: 'particle/particle-1', historyLength: 0, updatedAt: 1797441600000 },
        ],
      }),
    },
  })
  const view = await mount(panel, { host })
  // The bound session shows its jam + workspace.
  assert.ok(view.find({ text: /jam_0NZY20G5F/ }))
  assert.ok(view.find({ text: /proj-a/ }))
  // An unbound session shows the placeholder.
  assert.ok(view.find({ text: /未建会话/ }))
  assert.ok(view.find({ text: /capy-2-ef56gh78/ }))
  assert.deepEqual(view.errors, [])
  await view.unmount()
})
