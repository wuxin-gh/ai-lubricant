#!/usr/bin/env node
// Portable launcher for the Capy agent CLI.
//
// Resolves the entry scripts relative to this file, so the agent command stays valid
// wherever the repository lives. Two modes:
//   * `... acp [args]`  -> acp.ts   (ACP over stdio; Orca chat agents like devin)
//   * anything else      -> cli.ts   (terminal mode; argv prompt after `--`)
// Install it on PATH (e.g. /usr/local/bin/capy-agent) and Orca launches `capy-agent ...`.
import { spawn } from 'node:child_process'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const argv = process.argv.slice(2)
const acpMode = argv[0] === 'acp'
const entry = path.join(here, acpMode ? 'acp.ts' : 'cli.ts')

// Append the exact launch argv to the ACP debug log (only when acp mode, so it stays small).
if (acpMode) {
  try {
    const dir = path.join(process.env.HOME || '', '.capy-agent')
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 })
    fs.appendFileSync(path.join(dir, 'acp.log'), `${new Date().toISOString()} [launcher] argv=${JSON.stringify(argv)} cwd=${process.cwd()} HOME=${process.env.HOME} entry=${entry}\n`, { mode: 0o600 })
  } catch {}
}
const args = acpMode ? argv : argv

const child = spawn(process.execPath, [entry, ...args], {
  stdio: 'inherit',
  env: process.env,
})
child.on('close', (code) => process.exit(code ?? 0))
child.on('error', (error) => {
  process.stderr.write(`[capy] 无法启动 ${entry}：${error.message}\n`)
  process.exit(1)
})
