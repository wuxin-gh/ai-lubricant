// Reads the ACP side's session bindings from ~/.capy-agent/sessions/*.json.
//
// The ACP agent (capy-agent/acp.ts) persists one JSON file per Orca session id, holding
// the Capy jam it continues, the workspace (cwd), the model and the kept history. The
// plugin panel shows that mapping so you can verify Orca sessionId <-> Capy jam <-> cwd.
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

export interface SessionBinding {
  sessionId: string
  threadId: string | null
  cwd: string
  model: string
  historyLength: number
  updatedAt: number
}

function sessionsDir(): string {
  return path.join(os.homedir(), '.capy-agent', 'sessions')
}

/** Read every persisted session binding, newest first. Never throws. */
export function readSessionBindings(): SessionBinding[] {
  const out: SessionBinding[] = []
  let files: string[] = []
  try {
    files = fs.readdirSync(sessionsDir()).filter((name) => name.endsWith('.json'))
  } catch {
    return out
  }
  for (const name of files) {
    const file = path.join(sessionsDir(), name)
    try {
      const raw = JSON.parse(fs.readFileSync(file, 'utf8')) as Record<string, unknown>
      const sessionId = typeof raw.id === 'string' ? raw.id : ''
      if (!sessionId) continue
      const stat = fs.statSync(file)
      const history = Array.isArray(raw.history) ? raw.history : []
      out.push({
        sessionId,
        threadId: typeof raw.threadId === 'string' && raw.threadId ? raw.threadId : null,
        cwd: typeof raw.cwd === 'string' ? raw.cwd : '',
        model: typeof raw.model === 'string' ? raw.model : '',
        historyLength: history.length,
        updatedAt: stat.mtimeMs,
      })
    } catch {
      // Skip an unreadable / half-written file.
    }
  }
  out.sort((a, b) => b.updatedAt - a.updatedAt)
  return out
}

function cwdBindingsFile(): string {
  return path.join(os.homedir(), '.capy-agent', 'cwd-bindings.json')
}

function sessionsDirPath(): string {
  return sessionsDir()
}

/** Stale threshold: sessions/bindings idle longer than this are "paused". */
export const STALE_MS = 2 * 60 * 60_000

export interface ClearResult {
  removedSessions: number
  removedBindings: number
}

/**
 * Clear paused/stale sessions and workspace bindings.
 * - always: drop workspace (cwd) bindings older than STALE_MS
 * - always: delete session files idle longer than STALE_MS
 * - `all=true`: delete every session file and binding regardless of age
 */
export function clearPausedSessions(all = false, now = Date.now()): ClearResult {
  let removedSessions = 0
  let removedBindings = 0

  // Session files.
  try {
    for (const name of fs.readdirSync(sessionsDirPath())) {
      if (!name.endsWith('.json')) continue
      const file = path.join(sessionsDirPath(), name)
      try {
        const stat = fs.statSync(file)
        if (all || now - stat.mtimeMs > STALE_MS) {
          fs.unlinkSync(file)
          removedSessions += 1
        }
      } catch { /* skip */ }
    }
  } catch { /* no dir */ }

  // Legacy cwd-bindings file (from an earlier approach): drop it entirely.
  try {
    if (fs.existsSync(cwdBindingsFile())) {
      fs.unlinkSync(cwdBindingsFile())
      removedBindings = 1
    }
  } catch { /* ignore */ }

  return { removedSessions, removedBindings }
}
