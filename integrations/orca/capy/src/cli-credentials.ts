// Bridge the plugin's paired device into the CLI/ACP side's credential file.
//
// The Orca plugin stores its device credential in Orca's encrypted secret store
// (`capy.devices`), but the ACP agent that Orca launches (`devin acp ...` = our
// capy-agent) reads `~/.capy-agent/credentials.json`. Pairing from the plugin writes
// that file too, so Orca's Devin chat has a login, reads Capy's model catalog and
// stops showing "models have not loaded".
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

export interface CliCredentials {
  clientJwt: string
  sessionId: string
  orgId: string
  capyApiKey: string
  accountId: string
  deviceId: string
  deviceToken: string
  deviceName: string
  /** Optional per-account proxy so the ACP chat client's HTTP/SSE uses it too. */
  proxy?: { mode: 'direct' | 'network'; url: string }
}

function credentialsPath(): string {
  return path.join(os.homedir(), '.capy-agent', 'credentials.json')
}

/** Write the CLI credential file (0600). Best-effort: never throws into pairing. */
export function writeCliCredentials(creds: CliCredentials): void {
  try {
    const file = credentialsPath()
    fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 })
    const tmp = `${file}.${process.pid}.tmp`
    fs.writeFileSync(tmp, `${JSON.stringify(creds, null, 2)}\n`, { mode: 0o600 })
    fs.renameSync(tmp, file)
    try { fs.chmodSync(file, 0o600) } catch {}
  } catch {
    // The plugin must not fail pairing if the CLI file cannot be written.
  }
}

/** Update only the proxy field of the existing CLI credential file (no-op if absent). */
export function patchCliProxy(proxy: { mode: 'direct' | 'network'; url: string }): void {
  try {
    const file = credentialsPath()
    if (!fs.existsSync(file)) return
    const data = JSON.parse(fs.readFileSync(file, 'utf8')) as CliCredentials
    data.proxy = proxy
    fs.writeFileSync(file, `${JSON.stringify(data, null, 2)}\n`, { mode: 0o600 })
    try { fs.chmodSync(file, 0o600) } catch {}
  } catch {
    // Best-effort.
  }
}
