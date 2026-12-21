// Workspace path confinement, ported from the upstream headless device
// (src/adapters/capy/machine-path.ts). Every file handler goes through
// `confine()`: relative paths resolve inside the jam root, symlinks may not
// escape it, and write targets that are symlinks are refused.
import fs from 'node:fs'
import path from 'node:path'
import { WORKTREE_ROOT_HEADERS } from './endpoints.ts'

export type ConfineResult =
  | { readonly ok: true; readonly abs: string; readonly real: string }
  | { readonly ok: false; readonly reason: string }

export interface ConfineOptions {
  readonly mustExist?: boolean
  /** Write operations: refuse when the final segment itself is a symlink. */
  readonly denySymlinkTarget?: boolean
  readonly platform?: NodeJS.Platform
}

type PathImpl = typeof path.posix

function implOf(platform: NodeJS.Platform): PathImpl {
  return platform === 'win32' ? path.win32 : path.posix
}

function fold(value: string, platform: NodeJS.Platform): string {
  return platform === 'win32' ? value.toLowerCase() : value
}

function refuse(reason: string): ConfineResult {
  return { ok: false, reason }
}

/** Whether `target` is inside `base` (base itself counts). Uses `path.relative`, not startsWith. */
export function isInside(base: string, target: string, platform: NodeJS.Platform = process.platform): boolean {
  const p = implOf(platform)
  const rel = p.relative(fold(base, platform), fold(target, platform))
  if (rel === '') return true
  return rel !== '..' && !rel.startsWith(`..${p.sep}`) && !p.isAbsolute(rel)
}

interface WalkResult {
  readonly ok: true
  readonly real: string
  readonly exists: boolean
  readonly finalIsSymlink: boolean
}

/**
 * Walks from baseReal segment by segment with lstat/realpath.
 *
 * `existsSync` can't be used: it follows symlinks, so a dangling link reads as
 * "file does not exist" and a write would follow it outside the root.
 */
function walkWithinRoot(
  baseReal: string,
  abs: string,
  platform: NodeJS.Platform,
  p: PathImpl,
): WalkResult | { readonly ok: false; readonly reason: string } {
  const rest = p.relative(baseReal, abs)
  const segments = rest === '' ? [] : rest.split(p.sep).filter((segment) => segment !== '' && segment !== '.')
  let current = baseReal
  let finalIsSymlink = false
  let allExist = true
  for (let index = 0; index < segments.length; index += 1) {
    const segment = segments[index] as string
    const next = p.join(current, segment)
    if (!allExist) {
      current = next
      continue
    }
    let stat: fs.Stats
    try {
      stat = fs.lstatSync(next)
    } catch {
      allExist = false
      current = next
      continue
    }
    if (stat.isSymbolicLink()) {
      let target: string
      try {
        target = fs.realpathSync(next)
      } catch {
        return { ok: false, reason: 'dangling symlink' }
      }
      if (!isInside(baseReal, target, platform)) {
        return { ok: false, reason: 'symlink escapes worktree root' }
      }
      current = target
      finalIsSymlink = index === segments.length - 1
      continue
    }
    if (index < segments.length - 1 && !stat.isDirectory()) {
      return { ok: false, reason: 'not a directory' }
    }
    current = next
    finalIsSymlink = false
  }
  return { ok: true, real: current, exists: allExist, finalIsSymlink }
}

/** Resolves `raw` to a real path inside `root`, or refuses with a reason. */
export function confine(root: string, raw: unknown, options: ConfineOptions = {}): ConfineResult {
  const platform = options.platform ?? process.platform
  const p = implOf(platform)
  const value = String(raw ?? '').trim()
  if (!value) return refuse('path is required')
  if (value.includes('\0')) return refuse('path contains NUL')

  if (platform === 'win32') {
    if (/^[\\/]{2}/u.test(value)) return refuse('UNC/device path not allowed')
    if (/^[A-Za-z]:(?![\\/])/u.test(value)) return refuse('drive-relative path not allowed')
  }

  const baseAbs = p.resolve(root)
  try {
    if (!fs.existsSync(baseAbs)) fs.mkdirSync(baseAbs, { recursive: true, mode: 0o700 })
  } catch {
    return refuse('worktree root is not writable')
  }
  let baseReal: string
  try {
    baseReal = fs.realpathSync(baseAbs)
  } catch {
    return refuse('worktree root is not readable')
  }

  const abs = p.resolve(baseReal, value)
  if (!isInside(baseReal, abs, platform)) return refuse('outside worktree root')

  const walked = walkWithinRoot(baseReal, abs, platform, p)
  if (!walked.ok) return refuse(walked.reason)
  if (walked.finalIsSymlink && options.denySymlinkTarget) {
    return refuse('refusing to write through symlink')
  }
  if (walked.exists) return { ok: true, abs, real: walked.real }
  if (options.mustExist) return refuse('not found')
  return { ok: true, abs, real: walked.real }
}

function headerValue(headers: Record<string, string>, name: string): string {
  const wanted = name.toLowerCase()
  for (const [key, value] of Object.entries(headers)) {
    if (key.toLowerCase() === wanted) return String(value)
  }
  return ''
}

/** Which jam/thread a machine RPC is for, from its tunnel headers. */
export function jamIdOf(headers: Record<string, string>): string {
  for (const name of WORKTREE_ROOT_HEADERS) {
    const value = headerValue(headers, name).trim()
    if (value) return value.slice(0, 200)
  }
  return ''
}

interface RootEntry {
  readonly root: string
  readonly at: number
}

export interface JamRootRegistryOptions {
  readonly ttlMs?: number
  readonly capacity?: number
  readonly now?: () => number
}

/** jamId -> workspace root, TTL-bounded and LRU-capped so concurrent jams don't share a directory. */
export class JamRootRegistry {
  private readonly entries = new Map<string, RootEntry>()
  private readonly ttlMs: number
  private readonly capacity: number
  private readonly now: () => number

  constructor(options: JamRootRegistryOptions = {}) {
    this.ttlMs = Math.max(1000, options.ttlMs ?? 30 * 60_000)
    this.capacity = Math.max(1, options.capacity ?? 64)
    this.now = options.now ?? (() => Date.now())
  }

  get size(): number {
    return this.entries.size
  }

  set(jamId: string, root: string): void {
    if (!jamId) return
    this.entries.delete(jamId)
    this.entries.set(jamId, { root, at: this.now() })
    while (this.entries.size > this.capacity) {
      const oldest = this.entries.keys().next()
      if (oldest.done) break
      this.entries.delete(oldest.value)
    }
  }

  get(jamId: string): string | undefined {
    if (!jamId) return undefined
    const entry = this.entries.get(jamId)
    if (!entry) return undefined
    if (this.now() - entry.at > this.ttlMs) {
      this.entries.delete(jamId)
      return undefined
    }
    this.entries.delete(jamId)
    this.entries.set(jamId, entry)
    return entry.root
  }

  clear(): void {
    this.entries.clear()
  }
}

export function resolveMachineRoot(
  headers: Record<string, string>,
  base: string,
  registry: JamRootRegistry,
): string {
  const jamId = jamIdOf(headers)
  if (!jamId) return base
  return registry.get(jamId) ?? base
}

export { headerValue }
