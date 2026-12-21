// Orca trusted-worker 入口：把面板请求转给 MindmapService（只读 SQLite + 内存模型缓存）。
// 同时注册「在编辑区打开（全宽）」命令与对应面板 handler：写 .reqmind.reqmap 占位并 editor.open。
import type { OrcaWorkerApi } from 'orca/worker'
import { DEFAULT_DB_PATH, DEFAULT_TAXONOMY_PATH, MindmapService } from './service.ts'
import type { ServiceConfig } from './service.ts'
import { createOpenEditorHandler, hostDepsFor } from './open-editor.ts'

let services: MindmapService[] = []

async function readConfig(orca: OrcaWorkerApi): Promise<ServiceConfig> {
  let dbPath = DEFAULT_DB_PATH
  let taxonomyPath = DEFAULT_TAXONOMY_PATH
  try {
    const values = await orca.settings.get()
    const db = values?.dbPath
    const tax = values?.taxonomyPath
    if (typeof db === 'string' && db.trim()) dbPath = db.trim()
    if (typeof tax === 'string') taxonomyPath = tax.trim()
  } catch {
    /* 设置读取失败时回退到默认路径 */
  }
  return { dbPath, taxonomyPath }
}

export default function activate(orca: OrcaWorkerApi): void {
  const service = new MindmapService(() => readConfig(orca))
  services.push(service)
  orca.panels.handle('stats', async (input) => service.stats(input))
  orca.panels.handle('tree.root', async () => service.treeRoot())
  orca.panels.handle('tree.children', async (input) => service.treeChildren(input))
  orca.panels.handle('node.detail', async (input) => service.nodeDetail(input))
  orca.panels.handle('search', async (input) => service.search(input))

  // 「在编辑区打开（全宽）」：面板按钮（open.editor handler）与命令面板（req-mindmap.openInEditor）
  // 共用同一实现；只读原 DB，仅会向目标工作区写一个隐藏占位 .reqmind.reqmap（已存在则复用）。
  const openInEditor = createOpenEditorHandler(hostDepsFor(orca.host))
  orca.panels.handle('open.editor', async (input) => openInEditor(input))
  orca.commands.register('req-mindmap.openInEditor', async () => {
    const result = await openInEditor(undefined)
    if (result.ok) {
      return `已在编辑区打开需求用例导图（${result.path}${result.created ? '，已创建占位文件' : ''}）`
    }
    return `无法在编辑区打开：${result.error.message}`
  })
}

export function deactivate(): void {
  for (const service of services) service.close()
  services = []
}
