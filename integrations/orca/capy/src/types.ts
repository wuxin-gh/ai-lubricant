import type { MachineCapability, MachineAuditEntry } from './machine-handlers.ts'

export interface MachineContext {
  readonly base: string
  readonly root: string
  readonly capability?: MachineCapability
  readonly shell?: string
  readonly env?: Record<string, string | undefined>
  readonly audit?: (entry: MachineAuditEntry) => void
  readonly now?: () => number
}

/** What a headless device credential holds. */
export interface DeviceCredential {
  readonly orgId: string
  readonly deviceId: string
  readonly name: string
  readonly token: string
}

export interface DeviceInfo {
  readonly id: string
  readonly name: string
  readonly connected: boolean
}

/** Incoming control frames from the tunnel. */
export interface TunnelFrame {
  readonly type?: string
  readonly [key: string]: unknown
}
