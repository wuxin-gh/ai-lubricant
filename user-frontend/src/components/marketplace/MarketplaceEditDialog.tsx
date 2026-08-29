/**
 * 市场 manifest 通用编辑弹窗：mcp / 插件 / skill / 项目提示词共用一份，靠 ``mode`` 切形态。
 *
 * 从 ``MarketplaceAdmin.tsx`` 抽出，服务「从零新建/编辑市场条目」这一类场景——所以有
 * ID/Name/Publisher/Version 这些身份字段。榜单条目不走这里（它的身份来自上游同步，
 * 只需改安装细节），见 ``LeaderboardItemDetail``。
 */
import { useEffect, useState } from "react"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Textarea } from "@/components/ui/textarea"
import type { MarketplaceManifest } from "@/api/marketplaceAdmin"

export type EditMode = "mcp-remote" | "mcp-stdio" | "plugin" | "skill" | "prompt"

export function MarketplaceEditDialog({
  open,
  onOpenChange,
  mode,
  item,
  onSave,
}: {
  open: boolean
  onOpenChange: (v: boolean) => void
  mode: EditMode
  item: MarketplaceManifest | null
  onSave: (manifest: MarketplaceManifest) => Promise<void>
}) {
  const [form, setForm] = useState<Record<string, any>>(item || {})

  useEffect(() => {
    if (!item) {
      const base: Record<string, any> = {
        id: "",
        name: "",
        display_name: "",
        summary: "",
        publisher: "",
        category: "custom",
        tags: [],
        version: "latest",
        status: "published",
        resource: {},
      }
      if (mode === "mcp-remote") {
        base.kind = "mcp"
        base.resource = { type: "remote_mcp", transport: "sse", url: "" }
      } else if (mode === "mcp-stdio") {
        base.kind = "mcp"
        base.resource = { type: "stdio_mcp", command: "npx", args: [] }
      } else if (mode === "plugin") {
        base.kind = "editor_plugin"
        base.download_url = ""
        base.resource = { type: "editor_plugin", provider: "claude", package_format: "tar", entry: ".claude-plugin/marketplace.json" }
      } else if (mode === "prompt") {
        base.kind = "project_prompt"
        base.resource = {
          type: "project_prompt",
          content: "",
          providers: ["claude", "codex", "opencode"],
          target_files: ["CLAUDE.md", "AGENTS.md"],
        }
      } else {
        base.kind = "skill"
        base.source_url = ""
        base.install_method = "github_clone"
        base.resource = { type: "skill_package", source: "github", url: "", entry: "SKILL.md", ref: "main" }
      }
      setForm(base)
    } else {
      setForm(item)
    }
  }, [item, mode])

  const handleSubmit = () => {
    onSave(form as MarketplaceManifest)
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-2xl max-h-[80vh] overflow-y-auto">
        <DialogHeader><DialogTitle>{item ? "编辑资源" : "新建资源"}</DialogTitle></DialogHeader>
        <div className="space-y-4">
          <div className="grid grid-cols-2 gap-4">
            <div>
              <Label>ID *</Label>
              <Input value={form.id || ""} onChange={(e) => setForm({ ...form, id: e.target.value })} placeholder="publisher.name" />
            </div>
            <div>
              <Label>Name *</Label>
              <Input value={form.name || ""} onChange={(e) => setForm({ ...form, name: e.target.value })} />
            </div>
          </div>
          <div>
            <Label>Display Name *</Label>
            <Input value={form.display_name || ""} onChange={(e) => setForm({ ...form, display_name: e.target.value })} />
          </div>
          <div>
            <Label>Summary *</Label>
            <Input value={form.summary || ""} onChange={(e) => setForm({ ...form, summary: e.target.value })} />
          </div>
          <div className="grid grid-cols-2 gap-4">
            <div>
              <Label>Publisher</Label>
              <Input value={form.publisher || ""} onChange={(e) => setForm({ ...form, publisher: e.target.value })} />
            </div>
            <div>
              <Label>Category</Label>
              <Input value={form.category || ""} onChange={(e) => setForm({ ...form, category: e.target.value })} />
            </div>
          </div>
          <div className="grid grid-cols-2 gap-4">
            <div>
              <Label>Version</Label>
              <Input value={form.version || ""} onChange={(e) => setForm({ ...form, version: e.target.value })} />
            </div>
            <div>
              <Label>Status</Label>
              <Select value={form.status || "published"} onValueChange={(v) => setForm({ ...form, status: v })}>
                <SelectTrigger><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="published">published</SelectItem>
                  <SelectItem value="hidden">hidden</SelectItem>
                  <SelectItem value="draft">draft</SelectItem>
                </SelectContent>
              </Select>
            </div>
          </div>

          {mode === "mcp-remote" && (
            <>
              <div>
                <Label>URL * (HTTPS)</Label>
                <Input value={form.resource?.url || ""} onChange={(e) => setForm({ ...form, resource: { ...form.resource, url: e.target.value } })} placeholder="https://mcp.example.com/mcp" />
              </div>
              <div>
                <Label>Transport</Label>
                <Select value={form.resource?.transport || "sse"} onValueChange={(v) => setForm({ ...form, resource: { ...form.resource, transport: v } })}>
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="sse">sse</SelectItem>
                    <SelectItem value="streamable-http">streamable-http</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </>
          )}

          {mode === "mcp-stdio" && (
            <>
              <div>
                <Label>Command *</Label>
                <Input value={form.resource?.command || ""} onChange={(e) => setForm({ ...form, resource: { ...form.resource, command: e.target.value } })} placeholder="npx" />
              </div>
              <div>
                <Label>Args (JSON 数组)</Label>
                <Input value={JSON.stringify(form.resource?.args || [])} onChange={(e) => { try { setForm({ ...form, resource: { ...form.resource, args: JSON.parse(e.target.value) } }) } catch { /**/ } }} placeholder='["-y", "@package/name"]' />
              </div>
            </>
          )}

          {mode === "plugin" && (
            <>
              <div>
                <Label>Download URL * (HTTPS)</Label>
                <Input value={form.download_url || ""} onChange={(e) => setForm({ ...form, download_url: e.target.value })} placeholder="https://github.com/user/repo/archive/refs/heads/main.tar.gz" />
              </div>
              <div>
                <Label>Provider</Label>
                <Input value={form.resource?.provider || ""} onChange={(e) => setForm({ ...form, resource: { ...form.resource, provider: e.target.value } })} placeholder="claude" />
              </div>
            </>
          )}

          {mode === "skill" && (
            <>
              <div>
                <Label>下载方式</Label>
                <Select
                  value={form.install_method || "github_clone"}
                  onValueChange={(v) => setForm({ ...form, install_method: v })}
                >
                  <SelectTrigger><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="github_clone">GitHub 直连（节点 git clone）</SelectItem>
                    <SelectItem value="server_mirror">服务端镜像（预下载 + 离线可用）</SelectItem>
                  </SelectContent>
                </Select>
                {form.install_method === "server_mirror" ? (
                  <p className="mt-1 text-xs leading-4 text-muted-foreground">
                    选择服务端镜像后，先保存本条；再到资源页对该条目「镜像」，镜像就绪后节点才会从服务端拉取。
                    未镜像时兜底直连 GitHub。
                  </p>
                ) : (
                  <p className="mt-1 text-xs leading-4 text-muted-foreground">节点直接在会话里 git clone 该仓库，不依赖服务端镜像与预下载。</p>
                )}
              </div>
              <div>
                <Label>Source URL (HTTPS)</Label>
                <Input value={form.source_url || form.resource?.url || ""} onChange={(e) => setForm({ ...form, source_url: e.target.value, resource: { ...form.resource, url: e.target.value } })} placeholder="https://github.com/user/repo" />
              </div>
              <div className="grid grid-cols-2 gap-4">
                <div>
                  <Label>Path (optional)</Label>
                  <Input value={form.resource?.path || ""} onChange={(e) => setForm({ ...form, resource: { ...form.resource, path: e.target.value } })} placeholder="skills" />
                </div>
                <div>
                  <Label>Ref</Label>
                  <Input value={form.resource?.ref || "main"} onChange={(e) => setForm({ ...form, resource: { ...form.resource, ref: e.target.value } })} />
                </div>
              </div>
            </>
          )}

          {mode === "prompt" && (
            <>
              <div>
                <Label>提示词内容（Markdown）*</Label>
                <Textarea
                  rows={14}
                  className="font-mono text-xs"
                  value={form.resource?.content || ""}
                  onChange={(e) => setForm({ ...form, resource: { ...form.resource, content: e.target.value } })}
                />
              </div>
              <div>
                <Label>适用编辑器</Label>
                <div className="mt-2 flex flex-wrap gap-3">
                  {["claude", "codex", "opencode"].map((provider) => {
                    const providers = Array.isArray(form.resource?.providers) ? form.resource.providers : []
                    return (
                      <label key={provider} className="flex items-center gap-2 text-sm">
                        <input
                          type="checkbox"
                          checked={providers.includes(provider)}
                          onChange={(event) => setForm({
                            ...form,
                            resource: {
                              ...form.resource,
                              providers: event.target.checked
                                ? [...providers, provider]
                                : providers.filter((value: string) => value !== provider),
                            },
                          })}
                        />
                        {provider}
                      </label>
                    )
                  })}
                </div>
              </div>
            </>
          )}

          <div className="pt-4 flex justify-end gap-2">
            <Button variant="outline" onClick={() => onOpenChange(false)}>取消</Button>
            <Button onClick={handleSubmit}>保存</Button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  )
}
