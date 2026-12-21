// Machine RPC handlers, ported from the upstream headless device
// (device-tunnel.ts `machineResult` + machine-capability.ts).
//
// These run *locally on this computer*, driven by frames the Capy cloud sends
// down the device tunnel. `off` refuses everything, `files` allows file and
// worktree handlers only, `full` additionally runs bash at the current user's
// privileges — exactly like the Capy desktop app.
import { spawn } from 'node:child_process'
import { createHash, randomBytes } from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import type { MachineContext } from './types.ts'
import { confine } from './machine-path.ts'
import {
  AUDIT_COMMAND_LIMIT,
  BASH_OUTPUT_LIMIT,
  MAX_READ_BYTES,
} from './endpoints.ts'

export type MachineCapability = 'off' | 'files' | 'full'

const FILE_HANDLERS = [
  'worktree_ensure',
  'worktree_list',
  'read',
  'file_read',
  'write',
  'edit',
  'file_write',
]
const UNIMPLEMENTED_HANDLERS = ['bash_output', 'volume_landed', 'volume_probe']
const FULL_ONLY_HANDLERS = ['bash']

export function allowedHandlers(capability: MachineCapability): ReadonlySet<string> {
  if (capability === 'off') return new Set<string>()
  if (capability === 'files') return new Set<string>(FILE_HANDLERS)
  return new Set<string>([...FILE_HANDLERS, ...FULL_ONLY_HANDLERS])
}

/** Returns a refusal reason, or null when the handler may run. */
export function refusalFor(handler: string, capability: MachineCapability): string | null {
  const name = String(handler ?? '').trim()
  if (!name) return unavailableMessage('unknown')
  if (UNIMPLEMENTED_HANDLERS.includes(name)) return unavailableMessage(name)
  if (capability === 'off') return '所有机器工具已禁用（Remote capability = off）'
  if (FULL_ONLY_HANDLERS.includes(name) && capability !== 'full') {
    return '命令执行已禁用；需要时把 Remote capability 设为 full 并重启'
  }
  if (!allowedHandlers(capability).has(name)) return unavailableMessage(name)
  return null
}

function unavailableMessage(handler: string): string {
  return `无头设备未实现 ${handler}；浏览器/computer 等工具不会执行。`
}

export type MachineOutcome =
  | { readonly status: 'succeeded'; readonly result: unknown }
  | { readonly status: 'failed'; readonly error: { readonly code: string; readonly message: string } }

export function ok(result: unknown): MachineOutcome {
  return { status: 'succeeded', result }
}

export function fail(code: string, message: string): MachineOutcome {
  return { status: 'failed', error: { code, message } }
}

export function fileFailure(error: unknown): MachineOutcome {
  const code = (error as { code?: unknown } | null)?.code
  const message = error instanceof Error ? error.message : String(error)
  if (code === 'ENOENT') return fail('MachineServer.FileError', `not-found: ${message}`)
  if (code === 'EISDIR') return fail('MachineServer.FileError', `is-directory: ${message}`)
  if (code === 'EACCES' || code === 'EPERM') return fail('MachineServer.FileError', `permission-denied: ${message}`)
  return fail('MachineServer.FileError', `other: ${message}`)
}

/** Audit entry: command summary + duration + exit code. Never stdout/stderr (S-02). */
export interface MachineAuditEntry {
  readonly handler: string
  readonly command: string
  readonly durationMs: number
  readonly exitCode: number
}

const BASH_ENV_ALLOW = [
  'PATH', 'HOME', 'USER', 'LOGNAME', 'USERNAME', 'USERPROFILE', 'SHELL',
  'TMPDIR', 'TMP', 'TEMP', 'LANG', 'LC_ALL', 'LC_CTYPE', 'SystemRoot',
  'SystemDrive', 'WINDIR', 'ComSpec', 'PATHEXT', 'LOCALAPPDATA', 'APPDATA',
  'PROGRAMDATA', 'PROGRAMFILES', 'PROGRAMFILES(X86)', 'PROGRAMW6432',
  'PROCESSOR_ARCHITECTURE', 'NUMBER_OF_PROCESSORS',
] as const

const BASH_ENV_DENY = /(?:key|token|secret|password|passwd|credential|auth|cookie|capy|magpie|proxy|api)/iu

function bashEnv(source: Record<string, string | undefined>): Record<string, string> {
  const env: Record<string, string> = {}
  for (const name of BASH_ENV_ALLOW) {
    const value = source[name]
    if (typeof value === 'string' && value && !BASH_ENV_DENY.test(name)) env[name] = value
  }
  return {
    ...env,
    PS1: '',
    NO_COLOR: '1',
    TERM: 'dumb',
    LANG: 'C.UTF-8',
    LC_ALL: 'C.UTF-8',
    PAGER: 'cat',
    GIT_PAGER: 'cat',
    GH_PAGER: 'cat',
    COREPACK_ENABLE_DOWNLOAD_PROMPT: '0',
  }
}

function summarizeCommand(command: string): string {
  const text = command.replace(/\s+/gu, ' ').trim()
  return text.length > AUDIT_COMMAND_LIMIT ? `${text.slice(0, AUDIT_COMMAND_LIMIT)}…` : text
}

/** On timeout, kill the whole process group: killing only the direct child leaves grandchildren. */
export function killProcessGroup(child: ReturnType<typeof spawn>, detached: boolean): void {
  const pid = child.pid
  if (detached && typeof pid === 'number') {
    try {
      process.kill(-pid, 'SIGKILL')
      return
    } catch {
      // Process group may already be gone; fall through to single-process kill.
    }
  }
  try { child.kill('SIGKILL') } catch {}
  if (process.platform === 'win32' && pid) {
    try {
      spawn('taskkill', ['/pid', String(pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' }).unref()
    } catch {}
  }
}

function runBash(params: Record<string, unknown>, ctx: MachineContext): Promise<MachineOutcome> {
  const command = String(params.command ?? '')
  if (!command.trim()) return Promise.resolve(fail('MachineServer.Bash', 'bash command is empty'))
  const timeoutSeconds = Math.max(1, Math.min(600, Number(params.timeoutSeconds) || 120))
  const runCwd = path.resolve(ctx.root || ctx.base)
  try { fs.mkdirSync(runCwd, { recursive: true, mode: 0o700 }) } catch { /* best effort */ }

  const shell = String(ctx.shell ?? '').trim() || 'bash'
  const env = bashEnv(ctx.env ?? {})
  const startedAt = (ctx.now ?? Date.now)()
  const detached = process.platform !== 'win32'

  return new Promise<MachineOutcome>((resolve) => {
    let stdout = ''
    let stderr = ''
    let timedOut = false
    let settled = false
    let child: ReturnType<typeof spawn>
    try {
      // `-c`, not `-lc`: no profile (slow, and would import the user's PATH/aliases).
      child = spawn(shell, ['-c', command], { cwd: runCwd, env, windowsHide: true, detached })
    } catch (error) {
      resolve(fail('MachineServer.Bash', `Failed to start bash: ${error instanceof Error ? error.message : String(error)}`))
      return
    }
    const append = (current: string, chunk: Buffer): string => {
      if (current.length >= BASH_OUTPUT_LIMIT) return current
      return current + chunk.toString('utf8').slice(0, BASH_OUTPUT_LIMIT - current.length)
    }
    const timer = setTimeout(() => {
      timedOut = true
      killProcessGroup(child, detached)
    }, timeoutSeconds * 1000)
    timer.unref?.()
    child.stdout?.on('data', (chunk: Buffer) => { stdout = append(stdout, chunk) })
    child.stderr?.on('data', (chunk: Buffer) => { stderr = append(stderr, chunk) })
    child.on('error', (error) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      resolve(fail('MachineServer.Bash', `Failed to start bash: ${error.message}`))
    })
    child.on('close', (code) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      const exitCode = typeof code === 'number' ? code : -1
      const durationMs = (ctx.now ?? Date.now)() - startedAt
      try {
        ctx.audit?.({ handler: 'bash', command: summarizeCommand(command), durationMs, exitCode })
      } catch {
        // Audit failure must not change the command result.
      }
      resolve(ok({
        kind: 'bash',
        stdout,
        stderr,
        exitCode,
        durationMs,
        timedOut,
        // A non-zero exit must be visible to the model (only timeouts used to count).
        isError: timedOut || exitCode !== 0,
        ...(timedOut ? { landingNote: 'Command timed out and was stopped.' } : {}),
      }))
    })
  })
}

/** Atomic write: temp file in the same directory + rename; refuse symlink targets. */
export function writeFileSafely(file: string, content: string): void {
  const dir = path.dirname(file)
  const tmp = path.join(dir, `.capy-tmp-${process.pid}-${randomBytes(6).toString('hex')}`)
  fs.writeFileSync(tmp, content, { encoding: 'utf8', mode: 0o600 })
  try {
    try {
      if (fs.lstatSync(file).isSymbolicLink()) {
        throw Object.assign(new Error('refusing to write through symlink'), { code: 'ELOOP' })
      }
    } catch (error) {
      if ((error as { code?: unknown } | null)?.code === 'ENOENT') {
        // Target does not exist: a normal create.
      } else {
        throw error
      }
    }
    fs.renameSync(tmp, file)
  } catch (error) {
    try { fs.unlinkSync(tmp) } catch {}
    throw error
  }
}

function sizeOf(file: string): number | null {
  try {
    return fs.statSync(file).size
  } catch {
    return null
  }
}

/** Truncate by code point: String.slice would cut a surrogate pair in the middle. */
function truncateLine(line: string, maxChars: number): string {
  const points = Array.from(line)
  return points.length > maxChars
    ? `${points.slice(0, maxChars).join('')}... (line truncated to ${maxChars} chars)`
    : line
}

export function sha256OfText(text: string): string {
  return createHash('sha256').update(text).digest('hex')
}

/** Streaming hash: files larger than 8 MB are not read whole into memory. */
export function sha256OfFile(file: string): string {
  const hash = createHash('sha256')
  const fd = fs.openSync(file, 'r')
  const buffer = Buffer.allocUnsafe(64 * 1024)
  try {
    for (;;) {
      const read = fs.readSync(fd, buffer, 0, buffer.length, null)
      if (read <= 0) break
      hash.update(buffer.subarray(0, read))
    }
  } finally {
    fs.closeSync(fd)
  }
  return hash.digest('hex')
}

function confineOrRefuse(
  root: string,
  raw: unknown,
  options: { readonly mustExist?: boolean; readonly denySymlinkTarget?: boolean } = {},
): { ok: true; real: string } | MachineOutcome {
  const confined = confine(root, raw, {
    ...(options.mustExist ? { mustExist: true } : {}),
    ...(options.denySymlinkTarget ? { denySymlinkTarget: true } : {}),
  })
  if (confined.ok) return { ok: true, real: confined.real }
  const code = confined.reason === 'not found' ? 'MachineServer.FileError' : 'MachineServer.Refused'
  return fail(code, confined.reason)
}

/** Runs one machine RPC handler. Always returns a wrapped outcome, never throws. */
export async function machineResult(
  handler: string,
  params: Record<string, unknown>,
  context: string | MachineContext,
): Promise<MachineOutcome> {
  const ctx = contextOf(context)
  const capability = ctx.capability ?? 'files'

  const refusal = refusalFor(handler, capability)
  if (refusal) return fail('MachineServer.Unavailable', refusal)

  if (handler === 'worktree_ensure') {
    const requested = String(params.root ?? '')
    let root = ''
    let created = false
    if (requested) {
      // Always confined against `base`, not ctx.root.
      const confined = confineOrRefuse(ctx.base, requested)
      if ('status' in confined) return confined
      root = confined.real
      created = !fs.existsSync(root)
      try {
        fs.mkdirSync(root, { recursive: true, mode: 0o700 })
      } catch (error) {
        return fileFailure(error)
      }
    }
    return ok({ root, created, checkouts: [] })
  }
  if (handler === 'worktree_list') {
    const entries: { name: string; path: string }[] = []
    try {
      // Tolerate a not-yet-created base: listing before any worktree exists is an empty
      // list, not an error (the base dir is created lazily on the first worktree_ensure).
      if (fs.existsSync(ctx.base)) {
        for (const item of fs.readdirSync(ctx.base, { withFileTypes: true })) {
          if (!item.isDirectory()) continue
          entries.push({ name: item.name, path: path.join(ctx.base, item.name) })
        }
      }
    } catch (error) {
      return fileFailure(error)
    }
    entries.sort((a, b) => a.name.localeCompare(b.name))
    return ok({ kind: 'worktree_list', entries })
  }
  if (handler === 'bash') return await runBash(params, ctx)
  if (handler === 'read') {
    const confined = confineOrRefuse(ctx.root, params.path)
    if ('status' in confined) return confined
    try {
      const stat = fs.statSync(confined.real)
      if (stat.isDirectory()) return fail('MachineServer.FileError', `is-directory: ${confined.real}`)
      if (stat.size > MAX_READ_BYTES) {
        return ok({ kind: 'too-large', sizeBytes: stat.size, bytes: stat.size, isError: true })
      }
      const text = fs.readFileSync(confined.real, 'utf8')
      const offset = Math.max(1, Number(params.offset) || 1)
      const limit = Math.max(1, Math.min(10_000, Number(params.limit) || 2_000))
      const maxChars = Math.max(200, Math.min(100_000, Number(params.maxChars) || 20_000))
      const all = text.split(/\r?\n/u)
      const content = all
        .slice(offset - 1, offset - 1 + limit)
        .map((line) => truncateLine(line, maxChars))
        .join('\n')
      return ok({ kind: 'read', path: confined.real, content, offset, totalLines: all.length, isError: false })
    } catch (error) {
      return fileFailure(error)
    }
  }
  if (handler === 'write') {
    const confined = confineOrRefuse(ctx.root, params.path, { denySymlinkTarget: true })
    if ('status' in confined) return confined
    try {
      const content = String(params.content ?? '')
      fs.mkdirSync(path.dirname(confined.real), { recursive: true, mode: 0o700 })
      writeFileSafely(confined.real, content)
      return ok({ kind: 'write', path: confined.real, bytes: Buffer.byteLength(content), isError: false })
    } catch (error) {
      return fileFailure(error)
    }
  }
  if (handler === 'edit') {
    const confined = confineOrRefuse(ctx.root, params.path, { mustExist: true, denySymlinkTarget: true })
    if ('status' in confined) return confined
    try {
      const oldString = String(params.oldString ?? '')
      const newString = String(params.newString ?? '')
      if (!oldString || oldString === newString) {
        return fail('MachineServer.FileError', 'oldString must be non-empty and differ from newString')
      }
      const size = sizeOf(confined.real) ?? 0
      if (size > MAX_READ_BYTES) return fail('MachineServer.FileError', `file too large: ${size} bytes`)
      const text = fs.readFileSync(confined.real, 'utf8')
      const count = text.split(oldString).length - 1
      if (count === 0) return fail('MachineServer.FileError', `The text was not found in ${String(params.path)}`)
      if (count > 1 && params.replaceAll !== true) {
        return fail('MachineServer.FileError', `Found ${count} occurrences; provide more context or replaceAll`)
      }
      // split/join, not String.replace: `$&`/`$1` in newString would be substituted.
      const next = text.split(oldString).join(newString)
      writeFileSafely(confined.real, next)
      return ok({ kind: 'edit', path: confined.real, replacements: count, isError: false })
    } catch (error) {
      return fileFailure(error)
    }
  }
  if (handler === 'file_read') {
    const confined = confineOrRefuse(ctx.root, params.path)
    if ('status' in confined) return confined
    if (!fs.existsSync(confined.real)) return ok({ kind: 'missing', isError: false })
    try {
      const stat = fs.statSync(confined.real)
      if (stat.size > MAX_READ_BYTES) {
        return ok({ kind: 'too-large', sizeBytes: stat.size, bytes: stat.size, isError: true })
      }
      const text = fs.readFileSync(confined.real, 'utf8')
      return ok({ kind: 'read', path: confined.real, content: { text }, sha: sha256OfText(text), isError: false })
    } catch (error) {
      return fileFailure(error)
    }
  }
  if (handler === 'file_write') {
    const confined = confineOrRefuse(ctx.root, params.path, { denySymlinkTarget: true })
    if ('status' in confined) return confined
    try {
      const content = String(params.content ?? '')
      const size = sizeOf(confined.real) ?? 0
      if (size > MAX_READ_BYTES) return fail('MachineServer.FileError', `file too large: ${size} bytes`)
      const currentSha = fs.existsSync(confined.real) ? sha256OfFile(confined.real) : null
      const baseSha = typeof params.baseSha === 'string' ? params.baseSha : null
      if (baseSha !== null && currentSha !== baseSha) {
        return ok({ kind: 'conflict', currentSha, isError: false })
      }
      fs.mkdirSync(path.dirname(confined.real), { recursive: true, mode: 0o700 })
      writeFileSafely(confined.real, content)
      return ok({ kind: 'written', sha: sha256OfText(content), bytes: Buffer.byteLength(content), isError: false })
    } catch (error) {
      return fileFailure(error)
    }
  }
  return fail('MachineServer.Unavailable', `无头设备未实现 ${handler || 'unknown'}；浏览器/computer 等工具不会执行。`)
}

/** Third argument historically was a `string`; both a directory and a context object are accepted. */
function contextOf(value: string | MachineContext): MachineContext {
  if (typeof value === 'string') {
    const base = path.resolve(value)
    return { base, root: base }
  }
  const base = path.resolve(value.base)
  const root = path.resolve(value.root || value.base)
  return { ...value, base, root }
}
