// 「在编辑区打开（全宽）」逻辑：挑选目标工作区、写入 `.reqmind.reqmap` 占位文件并调用 editor.open。
// 纯逻辑与 IO 分离，便于测试用 mock host / temp 目录验证，不触碰真实工作区。
import { existsSync, readFileSync, statSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import type { HostApi } from 'orca/host'
import type { OpenEditorInput, OpenEditorOutput } from './protocol.ts'

/** 占位文件：editor 页面不依赖文件内容，只用来让 Orca 将该文件交给 .reqmap 自定义编辑器打开。 */
export const PLACEHOLDER_FILENAME = '.reqmind.reqmap'
export const PLACEHOLDER_CONTENT = '{"reqMindmap":1}\n'
/** 主人需求库所在工作区：找不到聚焦工作区时的首选回退路径。 */
export const PREFERRED_WORKSPACE_PATH = '/Users/wuxin/Desktop/work'

export interface WorkspaceRow {
  id: string
  kind: 'worktree' | 'folder'
  name: string
  path: string
  branch: string | null
  hostId: string | null
}

export interface WorkspaceListing {
  workspaces: WorkspaceRow[]
  truncated?: boolean
}

export interface FocusContext {
  workspaceId?: string
}

export type EditorOpenParams = { workspaceId: string; path: string; content?: string }

export interface OpenEditorDeps {
  /** 调 host.call('workspace.readContext')；返回聚焦工作区上下文或 null。 */
  readContext: () => Promise<FocusContext | null | undefined>
  /** 调 host.call('workspace.list')；返回所有工作区。 */
  listWorkspaces: () => Promise<WorkspaceListing | null | undefined>
  /** 调 host.call('editor.open', { workspaceId, path })。 */
  openEditor: (params: { workspaceId: string; path: string }) => Promise<unknown>
  /** 读取/写入占位文件；默认走真实 fs，测试可替换。 */
  readFile?: (path: string) => string | null
  writeFile?: (path: string, content: string) => void
  /** 路径比较是否可写（默认只检查目录存在）；测试可替换。 */
  isDirectory?: (path: string) => boolean
}

function hostErrorCode(err: unknown): string | undefined {
  if (err && typeof err === 'object' && 'code' in err) {
    const code = (err as { code?: unknown }).code
    return typeof code === 'string' ? code : undefined
  }
  return undefined
}

function hostErrorMessage(err: unknown): string {
  if (err instanceof Error) return err.message
  if (err && typeof err === 'object' && 'message' in err) {
    const msg = (err as { message?: unknown }).message
    if (typeof msg === 'string' && msg) return msg
  }
  return String(err)
}

function isLocalWorkspace(w: WorkspaceRow): boolean {
  return w.hostId == null || w.hostId === 'local'
}

function normalizePath(p: string): string {
  return p.replace(/[\\/]+$/, '') || '/'
}

/**
 * 选择目标工作区，优先级：
 * 1) 当前聚焦工作区（可写，且本地 / hostId 为空）；
 * 2) path 为 `/Users/wuxin/Desktop/work` 的本地工作区；
 * 3) 任一本地工作区（hostId 为 local 或 null）；
 * 4) 任一工作区（最后兜底；跨 host 由 editor.open 自己决定是否可开）。
 */
export function pickEditorWorkspace(
  focused: FocusContext | null | undefined,
  listing: WorkspaceListing | null | undefined,
  isDirectory: (path: string) => boolean = defaultIsDirectory
): { workspace: WorkspaceRow | null; reason?: string } {
  const workspaces = Array.isArray(listing?.workspaces) ? listing!.workspaces.slice() : []
  if (workspaces.length === 0) {
    return { workspace: null, reason: 'no_workspace' }
  }
  const writable = workspaces.filter((w) => {
    if (!w || typeof w.id !== 'string' || typeof w.path !== 'string') return false
    if (!isLocalWorkspace(w)) return false
    return isDirectory(w.path)
  })
  const pool = writable.length > 0 ? writable : workspaces

  const focusedId = focused?.workspaceId
  if (typeof focusedId === 'string' && focusedId) {
    const hit = pool.find((w) => w.id === focusedId) ?? workspaces.find((w) => w.id === focusedId)
    if (hit && isLocalWorkspace(hit) && isDirectory(hit.path)) {
      return { workspace: hit }
    }
  }
  const preferred = pool.find((w) => normalizePath(w.path) === normalizePath(PREFERRED_WORKSPACE_PATH))
  if (preferred) return { workspace: preferred }
  const local = pool.find((w) => isLocalWorkspace(w))
  if (local) return { workspace: local }
  return { workspace: pool[0] ?? null, reason: pool[0] ? undefined : 'no_workspace' }
}

function defaultIsDirectory(path: string): boolean {
  try {
    return statSync(path).isDirectory()
  } catch {
    return false
  }
}

function defaultReadFile(path: string): string | null {
  try {
    return existsSync(path) ? readFileSync(path, 'utf8') : null
  } catch {
    return null
  }
}

function defaultWriteFile(path: string, content: string): void {
  writeFileSync(path, content, { encoding: 'utf8', flag: 'wx' })
}

/** 写占位文件（已存在则复用、不覆盖；读取已有内容用于返回）。 */
export function writePlaceholderFile(
  dir: string,
  deps: Pick<OpenEditorDeps, 'readFile' | 'writeFile'> = {}
): { path: string; created: boolean; error?: { code: string; message: string } } {
  const read = deps.readFile ?? defaultReadFile
  const write = deps.writeFile ?? defaultWriteFile
  const filePath = join(dir, PLACEHOLDER_FILENAME)
  const existing = read(filePath)
  if (existing !== null) {
    return { path: filePath, created: false }
  }
  try {
    write(filePath, PLACEHOLDER_CONTENT)
    return { path: filePath, created: true }
  } catch (err) {
    // 并发场景下另一个请求已创建同文件：按已存在处理
    if (read(filePath) !== null) return { path: filePath, created: false }
    const code = hostErrorCode(err) || 'write_failed'
    return { path: filePath, created: false, error: { code, message: hostErrorMessage(err) } }
  }
}

export function createOpenEditorHandler(deps: OpenEditorDeps) {
  return async function openEditorInEditorTab(input?: OpenEditorInput | null): Promise<OpenEditorOutput> {
    void input
    let focused: FocusContext | null = null
    try {
      focused = (await deps.readContext()) ?? null
    } catch (err) {
      // 聚焦上下文读取失败不阻塞：仍可回落 workspace.list
      const code = hostErrorCode(err)
      if (code === 'capability_denied') {
        return {
          ok: false,
          error: {
            code: 'capability_denied',
            message: `缺少 workspace:read 权限，无法定位工作区：${hostErrorMessage(err)}`
          }
        }
      }
    }
    let listing: WorkspaceListing | null = null
    try {
      listing = (await deps.listWorkspaces()) ?? null
    } catch (err) {
      return {
        ok: false,
        error: {
          code: hostErrorCode(err) || 'workspace_list_failed',
          message: `读取工作区列表失败：${hostErrorMessage(err)}`
        }
      }
    }
    const { workspace, reason } = pickEditorWorkspace(focused, listing, deps.isDirectory ?? defaultIsDirectory)
    if (!workspace) {
      return {
        ok: false,
        error: {
          code: reason === 'no_workspace' ? 'no_workspace' : 'workspace_unavailable',
          message:
            reason === 'no_workspace'
              ? '没有可用工作区：请先在 Orca 中打开一个本地工作区（或包含 /Users/wuxin/Desktop/work 的工作区）后再试。'
              : '没有可写的本地工作区，无法创建 .reqmind.reqmap 占位文件。'
        }
      }
    }
    const placeholder = writePlaceholderFile(workspace.path, deps)
    if (placeholder.error) {
      return {
        ok: false,
        error: {
          code: placeholder.error.code,
          message: `无法写入占位文件 ${placeholder.path}：${placeholder.error.message}`
        }
      }
    }
    // editor.open 的 path 必须是相对工作区根的相对路径（不能是绝对路径）。
    const relativePath = PLACEHOLDER_FILENAME
    try {
      await deps.openEditor({ workspaceId: workspace.id, path: relativePath })
    } catch (err) {
      return {
        ok: false,
        error: {
          code: hostErrorCode(err) || 'editor_open_failed',
          message: `打开编辑区失败：${hostErrorMessage(err)}`
        }
      }
    }
    return {
      ok: true,
      opened: true,
      workspaceId: workspace.id,
      workspacePath: workspace.path,
      relativePath,
      path: placeholder.path,
      created: placeholder.created
    }
  }
}

/** 直接用 Orca worker 的 HostApi 构造依赖，供 worker.ts 注册与测试复用。 */
export function hostDepsFor(host: HostApi<'worker'>): OpenEditorDeps {
  return {
    readContext: () => host.call('workspace.readContext') as Promise<FocusContext | null>,
    listWorkspaces: () => host.call('workspace.list', {}) as Promise<WorkspaceListing | null>,
    openEditor: (params) => host.call('editor.open', params)
  }
}
