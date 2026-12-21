// Runs src/worker.ts's activate(orca) with the orca object Orca passes, over a mock host.
import { assert, mockHost, mountWorker, test } from 'orca/testing'
import * as main from './worker.ts'

/** A CapyDevice stand-in: no WebSocket, records how it was built. */
class FakeDevice {
  static instances: FakeDevice[] = []
  readonly options: { credential: { deviceId: string }; worktreeBase: string; capability: string }
  closed = false
  constructor(options: { credential: { deviceId: string }; worktreeBase: string; capability: string }) {
    this.options = options
    FakeDevice.instances.push(this)
  }
  get info() { return { id: this.options.credential.deviceId, name: 'n', connected: false } }
  async ensure(): Promise<void> {}
  close(): void { this.closed = true }
}

main.setDeviceFactory((options) => new FakeDevice(options as unknown as { credential: { deviceId: string }; worktreeBase: string; capability: string }) as unknown as import('./device').CapyDevice)

const SETTINGS = {
  workspaceRoot: '/tmp/capy-wt',
  deviceName: 'orca-test',
  capability: 'files',
  autoConnect: false,
}

const TOKEN = JSON.stringify({ orgId: 'org_1', deviceId: 'device_abc', name: 'orca-test', token: 'capyd_test' })

test('pairs a device, stores it in the device list, and reports it offline until it connects', async () => {
  const host = mockHost({ secrets: {}, settings: SETTINGS })
  const worker = await mountWorker(main, { host })

  // No device yet.
  assert.deepEqual(await worker.request('capy.devices'), { devices: [] })

  const answer = await worker.request('capy.pair', {
    kind: 'import',
    deviceId: 'device_abc',
    orgId: 'org_1',
    token: 'capyd_test',
    label: '小号 A',
  })
  assert.equal(answer.device.label, '小号 A')
  assert.equal(answer.device.connected, false)

  // The credential landed in the device list as JSON.
  const stored = host.data().secrets['capy.devices']
  assert.equal(typeof stored, 'string')
  const records = JSON.parse(stored as string) as Array<{ id: string; orgId: string; deviceId: string; token: string; label: string }>
  assert.equal(records.length, 1)
  assert.equal(records[0].orgId, 'org_1')
  assert.equal(records[0].deviceId, 'device_abc')
  assert.equal(records[0].token, 'capyd_test')
  assert.equal(records[0].label, '小号 A')
  assert.equal(typeof records[0].id, 'string')

  const list = await worker.request('capy.devices') as { devices: Array<{ attempts: number; workspaceBase: string }> }
  assert.equal(list.devices.length, 1)
  assert.equal(list.devices[0].attempts, 1)
  assert.match(list.devices[0].workspaceBase, /capy-wt\/小号-A$/)

  await worker.deactivate()
})

test('pairs several devices, each with its own tunnel workspace', async () => {
  const host = mockHost({ secrets: {}, settings: SETTINGS })
  const worker = await mountWorker(main, { host })

  await worker.request('capy.pair', { kind: 'import', deviceId: 'device_a', orgId: 'org_1', token: 'capyd_a', label: 'A' })
  await worker.request('capy.pair', { kind: 'import', deviceId: 'device_b', orgId: 'org_1', token: 'capyd_b', label: 'B' })

  const list = await worker.request('capy.devices') as { devices: Array<{ id: string; deviceId: string; label: string; workspaceBase: string }> }
  assert.equal(list.devices.length, 2)
  const bases = list.devices.map((device) => device.workspaceBase)
  assert.equal(bases.find((base) => base.endsWith('/A')), `${SETTINGS.workspaceRoot}/A`)
  assert.equal(bases.find((base) => base.endsWith('/B')), `${SETTINGS.workspaceRoot}/B`)

  // Connecting one device does not touch the other's attempt counter.
  await worker.request('capy.connect', { id: list.devices[0].id })
  const after = await worker.request('capy.devices') as { devices: Array<{ deviceId: string; attempts: number }> }
  const a = after.devices.find((device) => device.deviceId === 'device_a')
  const b = after.devices.find((device) => device.deviceId === 'device_b')
  assert.equal(a?.attempts, 2)
  assert.equal(b?.attempts, 1)

  await worker.deactivate()
})

test('pairing the same device again replaces it instead of duplicating', async () => {
  const host = mockHost({ secrets: {}, settings: SETTINGS })
  const worker = await mountWorker(main, { host })

  await worker.request('capy.pair', { kind: 'import', deviceId: 'device_a', orgId: 'org_1', token: 'capyd_a', label: 'A' })
  const answer = await worker.request('capy.pair', { kind: 'import', deviceId: 'device_a', orgId: 'org_1', token: 'capyd_a2', label: 'A' })
  assert.equal((answer.device as Record<string, unknown>).token, undefined)

  const list = await worker.request('capy.devices') as { devices: Array<{ deviceId: string; attempts: number }> }
  assert.equal(list.devices.length, 1)
  const stored = host.data().secrets['capy.devices'] as string
  assert.match(stored, /capyd_a2/)
  assert.doesNotMatch(stored, /capyd_a[^2]/)

  await worker.deactivate()
})

test('unpair removes one device and keeps the others', async () => {
  const host = mockHost({ secrets: {}, settings: SETTINGS })
  const worker = await mountWorker(main, { host })

  await worker.request('capy.pair', { kind: 'import', deviceId: 'device_a', orgId: 'org_1', token: 'capyd_a', label: 'A' })
  await worker.request('capy.pair', { kind: 'import', deviceId: 'device_b', orgId: 'org_1', token: 'capyd_b', label: 'B' })
  const devices = await worker.request('capy.devices') as { devices: Array<{ id: string; deviceId: string }> }
  const target = devices.devices.find((device) => device.deviceId === 'device_a')!

  await worker.request('capy.unpair', { id: target.id })
  const after = await worker.request('capy.devices') as { devices: Array<{ deviceId: string }> }
  assert.equal(after.devices.length, 1)
  assert.equal(after.devices[0].deviceId, 'device_b')

  await worker.deactivate()
})

test('unpair clears the stored device list when it is the only one', async () => {
  const host = mockHost({ secrets: {}, settings: SETTINGS })
  const worker = await mountWorker(main, { host })

  await worker.request('capy.pair', { kind: 'import', deviceId: 'device_a', orgId: 'org_1', token: 'capyd_a', label: 'A' })
  const devices = await worker.request('capy.devices') as { devices: Array<{ id: string }> }
  await worker.request('capy.unpair', { id: devices.devices[0].id })

  assert.deepEqual(await worker.request('capy.devices'), { devices: [] })
  assert.deepEqual(host.data().secrets['capy.devices'], JSON.stringify([]))

  await worker.deactivate()
})

test('migrates a single-device credential from 0.1.0 into the device list', async () => {
  const host = mockHost({
    secrets: { 'capy.device': TOKEN },
    settings: SETTINGS,
  })
  const worker = await mountWorker(main, { host })

  const list = await worker.request('capy.devices') as { devices: Array<{ deviceId: string; label: string }> }
  assert.equal(list.devices.length, 1)
  assert.equal(list.devices[0].deviceId, 'device_abc')
  assert.equal(list.devices[0].label, 'orca-test')

  // The legacy key is gone and the device list holds the migrated record.
  assert.deepEqual(host.data().secrets['capy.device'], undefined)
  const stored = JSON.parse(host.data().secrets['capy.devices'] as string) as Array<{ deviceId: string }>
  assert.equal(stored.length, 1)

  await worker.deactivate()
})

test('capy.update edits a device label and proxy, persisted to storage', async () => {
  const host = mockHost({ secrets: {}, settings: SETTINGS })
  const worker = await mountWorker(main, { host })

  const paired = await worker.request('capy.pair', { kind: 'import', deviceId: 'device_a', orgId: 'org_1', token: 'capyd_a', label: 'A' }) as { device: { id: string } }
  const id = paired.device.id

  const answer = await worker.request('capy.update', {
    id,
    label: '工作机',
    deviceName: 'workstation',
    proxy: { mode: 'network', url: 'http://127.0.0.1:7890' },
  }) as { device: { label: string; deviceName: string; proxy?: { mode: string; url: string } } }

  assert.equal(answer.device.label, '工作机')
  assert.equal(answer.device.deviceName, 'workstation')
  assert.equal(answer.device.proxy?.mode, 'network')
  assert.equal(answer.device.proxy?.url, 'http://127.0.0.1:7890')

  const stored = JSON.parse(host.data().secrets['capy.devices'] as string) as Array<{ id: string; label: string; proxy?: { mode: string } }>
  const rec = stored.find((r) => r.id === id)
  assert.equal(rec?.label, '工作机')
  assert.equal(rec?.proxy?.mode, 'network')

  await worker.deactivate()
})
