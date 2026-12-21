// 面板与 Orca frame / worker 的薄封装。预览 harness 通过 window.orca 提供同名 mock。
import type { ErrorInfo } from '../protocol.ts'

interface EditorDocumentLike {
  get?: () => Promise<unknown>
  onDidChange?: (handler: (doc: unknown) => void) => unknown
}

export interface FrameApi {
  plugin?: {
    request?: (name: string, input?: unknown, options?: unknown) => Promise<unknown>
  }
  on?: (event: string, handler: (payload: any) => void) => unknown
  storage?: {
    get?: (key: string) => Promise<unknown>
    set?: (key: string, value: unknown) => Promise<void>
  }
  document?: EditorDocumentLike
  host?: unknown
  theme?: string
}

/** 当前 frame 是否是自定义编辑器（editor frame 会注入 orca.document；面板没有）。 */
export function isEditorFrame(): boolean {
  return Boolean((globalThis as { orca?: FrameApi }).orca?.document)
}

/**
 * 自定义编辑器文档握手：编辑区只用来承载导图视图，不读也不写文件内容（`.reqmap` 只是占位）。
 * 但仍要调用一次 document.get / onDidChange，Orca 才会把文档交给编辑器、标签页才算就绪
 * （`orca plugin shot --editor` 也据此判断编辑器已拿到文档）。
 */
export function startDocumentHandshake(): void {
  const doc = frameApi()?.document
  if (!doc) return
  try {
    doc.onDidChange?.(() => {})
  } catch {
    /* ignore */
  }
  try {
    void doc.get?.().catch(() => {})
  } catch {
    /* ignore */
  }
}

export function frameApi(): FrameApi | undefined {
  return (globalThis as { orca?: FrameApi }).orca
}

export function hasFrameApi(): boolean {
  return Boolean(frameApi()?.plugin?.request)
}

export function currentTheme(): 'dark' | 'light' {
  const attr = document.documentElement.dataset.theme
  return attr === 'light' ? 'light' : 'dark'
}

export function applyTheme(theme: 'dark' | 'light'): void {
  document.documentElement.dataset.theme = theme
  document.documentElement.classList.toggle('light', theme === 'light')
  document.documentElement.classList.toggle('dark', theme === 'dark')
}

export function subscribeTheme(onTheme: (theme: 'dark' | 'light') => void): () => void {
  const api = frameApi()
  if (api && typeof api.on === 'function') {
    try {
      api.on('theme', (payload: any) => {
        const scheme = payload?.colorScheme
        if (scheme === 'light' || scheme === 'dark') onTheme(scheme)
      })
    } catch {
      /* ignore */
    }
  }
  return () => {}
}

export async function pluginRequest<T = unknown>(name: string, input?: unknown): Promise<T> {
  const api = frameApi()
  if (!api?.plugin?.request) {
    const err = new Error('orca.plugin.request 不可用（请通过 Orca 面板或预览 harness 打开）') as Error & { code?: string }
    err.code = 'unavailable'
    throw err
  }
  return (await api.plugin.request(name, input)) as T
}

export function errorFromUnknown(err: unknown): ErrorInfo {
  const e = err as { code?: string; message?: string } | undefined
  return {
    code: e?.code || 'unavailable',
    message: e?.message || String(err)
  }
}
