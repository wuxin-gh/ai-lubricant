import { useEffect, useMemo, useRef, useState } from "react"
import { CheckCircle2, FileArchive, FileCog, UploadCloud, X, XCircle } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import { Textarea } from "@/components/ui/textarea"
import { toast } from "sonner"
import { uploadNodeVersion } from "@/api/marketplaceAdmin"

export type NodeVersionManifest = Record<string, any>

type Recognized = {
  file: File
  filename: string
  role: "execution" | "management" | "runtime" | ""
  component: "node" | "agent-compose" | ""
  platform: string
  arch: string
  format: string
  ok: boolean
}

// 与服务端 validator.identify_node_asset 一致的文件名识别。
function identify(file: File): Recognized {
  const name = file.name.trim()
  const bin = /^(node-execution|agent-compose-node-management)-(linux|darwin|windows)-(amd64|arm64)(\.exe)?$/.exec(name)
  if (bin) {
    const [, base, platform, arch, exe] = bin
    const validExe = platform === "windows" ? !!exe : !exe
    return {
      file, filename: name, ok: validExe,
      role: base === "node-execution" ? "execution" : "management",
      component: "node", platform, arch, format: "executable",
    }
  }
  const rt = /^agent-compose-runtime-(linux|darwin|windows)-(amd64|arm64)\.tar\.gz$/.exec(name)
  if (rt) {
    const [, platform, arch] = rt
    return { file, filename: name, ok: true, role: "runtime", component: "agent-compose", platform, arch, format: "tar.gz" }
  }
  return { file, filename: name, ok: false, role: "", component: "", platform: "", arch: "", format: "" }
}

const ROLE_LABEL: Record<string, string> = {
  execution: "节点程序 · 执行节点",
  management: "节点程序 · 管理节点",
  runtime: "agent-compose Runtime",
}

function formatSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

export function NodeVersionEditor({ open, onOpenChange, item, onSave }: {
  open: boolean; onOpenChange: (v: boolean) => void; item: NodeVersionManifest | null
  onSave: (manifest: NodeVersionManifest) => Promise<void>
}) {
  const [version, setVersion] = useState("")
  const [versionNotes, setVersionNotes] = useState("")
  const [status, setStatus] = useState("published")
  const [testVersion, setTestVersion] = useState(false)
  const [files, setFiles] = useState<Recognized[]>([])
  const [dragging, setDragging] = useState(false)
  const [uploading, setUploading] = useState(false)
  const inputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    setVersion(item?.version || "")
    setVersionNotes(item?.version_notes || "")
    setStatus(item?.status || "published")
    setTestVersion(!!item?.test_version)
    setFiles([])
  }, [item, open])

  const addFiles = (incoming: FileList | File[] | null) => {
    const parsed = Array.from(incoming || []).map(identify)
    if (!parsed.length) return
    // 按文件名去重后追加，支持多次拖拽累加。
    setFiles((prev) => {
      const seen = new Set(prev.map((f) => f.filename))
      return [...prev, ...parsed.filter((f) => !seen.has(f.filename))]
    })
  }

  const removeFile = (name: string) => setFiles((prev) => prev.filter((f) => f.filename !== name))

  const anyInvalid = files.some((f) => !f.ok)
  const canSubmit = item
    ? !!versionNotes.trim()
    : !!version.trim() && !!versionNotes.trim() && files.length > 0 && !anyInvalid

  const submit = async () => {
    if (item) {
      await onSave({ ...item, version_notes: versionNotes, status, test_version: testVersion })
      return
    }
    setUploading(true)
    try {
      const form = new FormData()
      form.append("version", version)
      form.append("version_notes", versionNotes)
      form.append("status", status)
      form.append("test_version", String(testVersion))
      files.forEach((f) => form.append("files", f.file))
      await uploadNodeVersion(form)
      toast.success("节点版本已上传到 GitHub Releases")
      onOpenChange(false)
    } catch (error) {
      toast.error(error instanceof Error ? error.message : String(error))
    } finally {
      setUploading(false)
    }
  }

  const existingAssets: any[] = useMemo(() => (Array.isArray(item?.assets) ? item!.assets : []), [item])

  return <Dialog open={open} onOpenChange={onOpenChange}>
    <DialogContent className="max-w-xl max-h-[85vh] overflow-y-auto">
      <DialogHeader>
        <DialogTitle>{item ? "编辑版本信息" : "上传新版本"}</DialogTitle>
      </DialogHeader>
      <div className="space-y-5">
        {/* 版本信息 */}
        <div className="space-y-3">
          {!item && (
            <div className="space-y-1.5">
              <Label>版本号</Label>
              <Input value={version} onChange={(e) => setVersion(e.target.value)} placeholder="1.2.3（semver）" />
            </div>
          )}
          <div className="space-y-1.5">
            <Label>版本说明</Label>
            <Textarea rows={5} value={versionNotes} onChange={(e) => setVersionNotes(e.target.value)} placeholder="本次发布内容、修复与注意事项" />
          </div>
          <div className="flex items-center justify-between rounded-lg border px-3 py-2.5">
            <div className="space-y-0.5">
              <div className="text-sm font-medium">测试版本</div>
              <div className="text-xs text-muted-foreground">测试版在资源页标记徽章，不会默认选中</div>
            </div>
            <Switch checked={testVersion} onCheckedChange={setTestVersion} />
          </div>
          <div className="space-y-1.5">
            <Label>发布状态</Label>
            <Select value={status} onValueChange={setStatus}>
              <SelectTrigger><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="published">已发布（资源页可见）</SelectItem>
                <SelectItem value="draft">草稿（资源页不可见）</SelectItem>
              </SelectContent>
            </Select>
          </div>
        </div>

        {/* 上传区 */}
        {!item && (
          <div className="space-y-2">
            <Label>程序文件</Label>
            <div
              role="button"
              tabIndex={0}
              onClick={() => inputRef.current?.click()}
              onKeyDown={(e) => { if (e.key === "Enter" || e.key === " ") inputRef.current?.click() }}
              onDragOver={(e) => { e.preventDefault(); setDragging(true) }}
              onDragLeave={() => setDragging(false)}
              onDrop={(e) => { e.preventDefault(); setDragging(false); addFiles(e.dataTransfer.files) }}
              className={`flex flex-col items-center justify-center gap-2 rounded-lg border-2 border-dashed px-4 py-8 text-center transition-colors cursor-pointer ${dragging ? "border-primary bg-primary/5" : "border-muted-foreground/25 hover:border-primary/50 hover:bg-muted/40"}`}
            >
              <UploadCloud className="size-7 text-muted-foreground" />
              <div className="text-sm font-medium">拖拽文件到此处，或点击选择</div>
              <div className="text-xs text-muted-foreground">支持一次多选多个平台/架构；平台、架构、类型由文件名自动识别</div>
            </div>
            <input ref={inputRef} type="file" multiple className="hidden" onChange={(e) => { addFiles(e.target.files); e.currentTarget.value = "" }} />

            <div className="rounded-md bg-muted/40 px-3 py-2 text-[11px] leading-relaxed text-muted-foreground">
              节点程序：<code className="font-mono">node-execution-&lt;os&gt;-&lt;arch&gt;[.exe]</code>、<code className="font-mono">agent-compose-node-management-&lt;os&gt;-&lt;arch&gt;[.exe]</code>
              <br />Runtime：<code className="font-mono">agent-compose-runtime-&lt;os&gt;-&lt;arch&gt;.tar.gz</code>
            </div>

            {files.length > 0 && (
              <div className="space-y-2">
                {files.map((f) => (
                  <div key={f.filename} className={`flex items-center gap-3 rounded-lg border px-3 py-2 ${f.ok ? "" : "border-destructive/40 bg-destructive/5"}`}>
                    {f.role === "runtime" ? <FileArchive className="size-5 shrink-0 text-muted-foreground" /> : <FileCog className="size-5 shrink-0 text-muted-foreground" />}
                    <div className="min-w-0 flex-1">
                      <div className="truncate font-mono text-xs">{f.filename}</div>
                      <div className="mt-0.5 flex items-center gap-1.5 text-[11px]">
                        {f.ok ? (
                          <><CheckCircle2 className="size-3 text-emerald-500" /><span className="text-muted-foreground">{ROLE_LABEL[f.role]} · {f.platform}/{f.arch} · {formatSize(f.file.size)}</span></>
                        ) : (
                          <><XCircle className="size-3 text-destructive" /><span className="text-destructive">文件名不符合规范，无法上传</span></>
                        )}
                      </div>
                    </div>
                    <button type="button" onClick={() => removeFile(f.filename)} className="rounded-md p-1 text-muted-foreground hover:bg-muted hover:text-foreground"><X className="size-4" /></button>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}

        {/* 编辑已有版本时的资产概览 */}
        {item && existingAssets.length > 0 && (
          <div className="space-y-2">
            <Label>已有资产（{existingAssets.length}）</Label>
            <div className="space-y-1.5">
              {existingAssets.map((a: any, i: number) => (
                <div key={i} className="flex items-center gap-3 rounded-lg border px-3 py-2 text-xs">
                  {a.role === "runtime" ? <FileArchive className="size-4 shrink-0 text-muted-foreground" /> : <FileCog className="size-4 shrink-0 text-muted-foreground" />}
                  <span className="truncate font-mono">{a.filename || `${a.role}-${a.platform}-${a.arch}`}</span>
                  <span className="ml-auto shrink-0 text-muted-foreground">{ROLE_LABEL[a.role] || a.role} · {a.platform}/{a.arch}</span>
                </div>
              ))}
            </div>
            <p className="text-[11px] text-muted-foreground">补充其他平台资产请关闭后用「上传新版本」，相同版本号会合并到同一 Release。</p>
          </div>
        )}

        <div className="flex justify-end gap-2 border-t pt-4">
          <Button variant="outline" onClick={() => onOpenChange(false)}>取消</Button>
          <Button disabled={uploading || !canSubmit} onClick={() => void submit()}>{uploading ? "上传中..." : item ? "保存" : "上传并发布"}</Button>
        </div>
      </div>
    </DialogContent>
  </Dialog>
}
