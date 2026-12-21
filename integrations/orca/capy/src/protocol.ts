// The panel <-> worker contract, declared once: src/panel.tsx and src/worker.ts both read it.
import type { ProxySetting } from './proxy.ts'
export {}

declare module 'orca' {
  interface PluginRequests {
    /** All paired devices and their current tunnel state. */
    'capy.devices': { output: { devices: DeviceStatus[] } }
    /** Pair a new device: paste a login blob, or import deviceId/orgId/capyd_ token. */
    'capy.pair': {
      input: {
        kind?: 'login' | 'import'
        token?: string
        deviceId?: string
        orgId?: string
        deviceName?: string
        label?: string
      }
      output: { device: DeviceStatus }
    }
    /** Remove one device: closes its tunnel and drops its token. */
    'capy.unpair': { input: { id: string }; output: { ok: true } }
    /** Start or reconnect one device's tunnel, or all of them when no id is given. */
    'capy.connect': { input?: { id?: string }; output: { connected: boolean; error: string } }
    /** Last machine RPC calls one device answered, newest first. */
    'capy.activity': { input?: { id?: string }; output: { items: ActivityItem[] } }
    /** Session bindings: Orca sessionId <-> Capy jam <-> workspace, newest first. */
    'capy.sessions': { output: { sessions: SessionBinding[] } }
    /** Clear paused/stale sessions & workspace bindings (all=true clears everything). */
    'capy.clearSessions': { input?: { all?: boolean }; output: { removedSessions: number; removedBindings: number } }
    /** Edit a paired device's label / device name / proxy (applies on next connect). */
    'capy.update': {
      input: {
        id: string
        label?: string
        deviceName?: string
        proxy?: ProxySetting
      }
      output: { device: DeviceStatus }
    }
  }
  interface PluginPanelEvents {
    /** The device list changed; the payload is what capy.devices now answers. */
    'capy.status': { devices: DeviceStatus[] }
    /** One machine RPC was answered on some device; feeds that device's activity list. */
    'capy.activity': { deviceId: string; item: ActivityItem }
  }
}

/** One paired device, as the panel's list shows it. */
export type DeviceStatus = {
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

/** One answered machine RPC, as the panel's activity list shows it. */
export type ActivityItem = {
  handler: string
  command?: string
  ok: boolean
  durationMs: number
  at: number
  detail?: string
}

/** One ACP session's binding: which Capy jam it continues and in which workspace. */
export type SessionBinding = {
  /** Orca's session id (the id this side answers in session/new & session/load). */
  sessionId: string
  /** Capy jam/thread this session continues; empty when no turn has run yet. */
  threadId: string | null
  /** Workspace the jam belongs to. */
  cwd: string
  model: string
  /** Number of messages kept for context. */
  historyLength: number
  /** Last update time (epoch ms) of the session file. */
  updatedAt: number
}
