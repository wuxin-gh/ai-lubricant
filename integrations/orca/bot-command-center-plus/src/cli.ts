import { constants } from 'node:fs'
import { access, stat } from 'node:fs/promises'
import { posix } from 'node:path'

interface CliContext {
  platform: string
  command?: string
  resourcesPath?: string
  workerEntry?: string
  execPath?: string
  path?: string
}

function* onPath(command: string, path: string | undefined) {
  // Do not let an empty or relative PATH entry select a file in the working directory.
  for (const dir of (path ?? '/usr/bin:/bin').split(':')) {
    if (posix.isAbsolute(dir)) yield posix.join(dir, command)
  }
}

function* macCandidates(ctx: CliContext, command: string) {
  if (posix.isAbsolute(command)) yield command
  else if (command && !command.includes('/')) yield* onPath(command, ctx.path)

  // The trusted worker is forked separately from agent shells. Normally Electron
  // exposes the outer app's Resources directory even in a nested Helper process.
  if (ctx.resourcesPath && posix.isAbsolute(ctx.resourcesPath)) {
    yield posix.join(ctx.resourcesPath, 'bin', 'orca')
  }
  const entry = ctx.workerEntry?.match(/^(\/.+\.app\/Contents\/Resources)\/app\.asar(?:\.unpacked)?\/out\/main\/plugin-host-entry\.js$/)
  if (entry) yield posix.join(entry[1], 'bin', 'orca')

  // Only accept the host executable's known bundle layouts. Never search parent
  // directories, guess the app name or pick another copy from Downloads.
  const exec = ctx.execPath
  if (exec && posix.isAbsolute(exec)) {
    for (const suffix of [
      '/Contents/MacOS/Orca',
      '/Contents/Frameworks/Orca Helper.app/Contents/MacOS/Orca Helper',
      '/Contents/Helpers/Orca Agents.app/Contents/MacOS/Orca Agents'
    ]) {
      if (exec.endsWith('.app' + suffix)) {
        yield posix.join(exec.slice(0, -suffix.length), 'Contents', 'Resources', 'bin', 'orca')
        break
      }
    }
  }
  yield* onPath('orca', ctx.path)
}

export async function resolveOrcaCli(ctx: CliContext = {
  platform: process.platform,
  command: process.env.ORCA_CLI_COMMAND,
  resourcesPath: (process as NodeJS.Process & { resourcesPath?: string }).resourcesPath,
  workerEntry: process.argv[1],
  execPath: process.execPath,
  path: process.env.PATH
}): Promise<string> {
  const command = ctx.command?.trim() ?? ''
  if (ctx.platform !== 'darwin') return command || 'orca'

  const seen = new Set<string>()
  for (const file of macCandidates(ctx, command)) {
    if (seen.has(file)) continue
    seen.add(file)
    try {
      if (!(await stat(file)).isFile()) continue
      await access(file, constants.X_OK)
      return file
    } catch {
      // A moved app or a stale shortcut must not hide a usable host CLI.
    }
  }
  throw Object.assign(new Error('Orca CLI unavailable'), { code: 'ENOENT' })
}

export function isCliUnavailable(error: unknown): boolean {
  const code = (error as NodeJS.ErrnoException | null)?.code
  return code === 'ENOENT' || code === 'ENOTDIR' || code === 'EACCES' || code === 'ENOEXEC' || code === 'EPERM'
}
