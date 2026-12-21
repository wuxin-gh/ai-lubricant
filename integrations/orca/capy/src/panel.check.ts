// `orca plugin check` renders the panel once per scenario, each with the worker on a fresh
// host. Seed what the worker reads so check shows more than the first state.
import { defineCheck } from 'orca/testing'

function device(overrides: Record<string, unknown> = {}) {
  return {
    id: 'd1',
    label: '小号 A',
    deviceName: 'orca-dev',
    deviceId: 'device_a',
    orgId: 'org_1',
    capability: 'files',
    workspaceBase: '/Users/me/.capy/worktrees/小号 A',
    connected: false,
    connectedAt: null,
    attempts: 0,
    lastError: '',
    ...overrides,
  }
}

export default defineCheck({
  empty: {
    requests: {
      'capy.devices': { devices: [] },
      'capy.activity': { items: [] },
      'capy.sessions': { sessions: [] },
    },
  },
  multiple: {
    requests: {
      'capy.devices': {
        devices: [
          device({ id: 'd1', label: '小号 A', attempts: 1, lastError: '设备令牌被 Capy 拒绝，请重新配对设备' }),
          device({ id: 'd2', label: '小号 B', connected: true, connectedAt: 1797441600000, attempts: 1 }),
          device({ id: 'd3', label: '小号 C', attempts: 2, lastError: 'Capy 设备隧道在 ready 前被关闭（code=1006）' }),
        ],
      },
      'capy.activity': {
        items: [
          { handler: 'bash', command: 'git status', ok: true, durationMs: 42, at: 1797441600000 },
          { handler: 'write', ok: true, durationMs: 3, at: 1797441590000 },
        ],
      },
      'capy.sessions': {
        sessions: [
          { sessionId: 'capy-1-ab12cd34', threadId: 'jam_0NZY20G5F', cwd: '/Users/me/proj-a', model: 'particle/particle-1', historyLength: 6, updatedAt: 1797441700000 },
          { sessionId: 'capy-2-ef56gh78', threadId: null, cwd: '/Users/me/proj-b', model: 'particle/particle-1', historyLength: 0, updatedAt: 1797441600000 },
        ],
      },
    },
  },
})
