// File logger for the ACP server: appends every inbound/outbound JSON-RPC line, the
// launch argv, model-catalog load result and prompt turns to ~/.capy-agent/acp.log so
// we can see exactly what Orca sends and what we answer (no guessing).
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

const DIR = path.join(os.homedir(), '.capy-agent')
const FILE = path.join(DIR, 'acp.log')
const MAX_BYTES = 4 * 1024 * 1024

function ensureDir(): void {
  try { fs.mkdirSync(DIR, { recursive: true, mode: 0o700 }) } catch {}
}

/** Truncate the log when it grows past MAX_BYTES so it never fills the disk. */
function rotateIfNeeded(): void {
  try {
    const stat = fs.statSync(FILE)
    if (stat.size > MAX_BYTES) fs.renameSync(FILE, `${FILE}.1`)
  } catch {}
}

export function acpLog(event: string, detail?: unknown): void {
  ensureDir()
  rotateIfNeeded()
  const stamp = new Date().toISOString()
  let body = ''
  if (detail !== undefined) {
    try { body = ` ${typeof detail === 'string' ? detail : JSON.stringify(detail)}` } catch { body = ` ${String(detail)}` }
  }
  try {
    fs.appendFileSync(FILE, `${stamp} [pid ${process.pid}] ${event}${body}\n`, { mode: 0o600 })
  } catch {}
}

export const ACP_LOG_FILE = FILE
