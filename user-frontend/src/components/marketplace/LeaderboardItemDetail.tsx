/**
 * 榜单条目编辑弹窗（居中 Dialog，宽版）。
 *
 * 只负责「改」：仓库/热度/时间戳这些上游事实在卡片的「信息」按钮里看（``LeaderboardItemInfo``），
 * 这里不重复堆一遍，省下的纵向空间给描述框。
 *
 * 仅浏览（installable=false）只是个开关——资源中心不提供下载入口，但发布后照样给用户看，
 * 所以仅浏览条目一样能改所有展示字段。类型（target_module）由上游榜单决定，不在这里改。
 *
 * 写回口径（与后端 ``update_curation`` 白名单一致）：
 * - 直接改原列：installable / labels / launch_spec（同步不覆盖）。
 * - 走 admin_overrides：description / language / upstream_category / topics / use_cases
 *   （空串/空数组=清除覆盖回落上游）。
 */
import { useEffect, useState } from "react"
import { FileText, HelpCircle, Save, Settings2, Sparkles, Tags } from "lucide-react"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { NativeSelect, NativeSelectOption } from "@/components/ui/native-select"
import { Separator } from "@/components/ui/separator"
import { Switch } from "@/components/ui/switch"
import { Textarea } from "@/components/ui/textarea"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import {
  updateLeaderboardItem,
  type LeaderboardItem,
} from "@/api/marketplaceAdmin"
import {
  CURATED_LABELS,
  LABEL_HINTS,
  LABEL_TEXT,
  LAUNCH_TRANSPORTS,
  MODULE_LABELS,
} from "./leaderboard-labels"
import { LeaderboardTagInput } from "./LeaderboardTagInput"
import { toast } from "sonner"

/** 项名后面的问号：说明文字挪进 tooltip，表单里不再堆一行行小字。 */
function Hint({ text }: { text: string }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button type="button" aria-label="说明" className="text-muted-foreground/60 hover:text-foreground">
          <HelpCircle className="h-3.5 w-3.5" />
        </button>
      </TooltipTrigger>
      <TooltipContent>{text}</TooltipContent>
    </Tooltip>
  )
}

function Field({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return (
    <div className="space-y-1.5">
      <Label className="flex items-center gap-1 text-xs font-medium text-muted-foreground">
        {label}
        {hint ? <Hint text={hint} /> : null}
      </Label>
      {children}
    </div>
  )
}

function SectionHeader({ icon: Icon, title, hint }: { icon: React.ComponentType<{ className?: string }>; title: string; hint?: string }) {
  return (
    <div className="flex items-center gap-2">
      <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md bg-primary/10 text-primary">
        <Icon className="h-4 w-4" />
      </div>
      <div className="flex items-center gap-1 text-sm font-semibold">
        {title}
        {hint ? <Hint text={hint} /> : null}
      </div>
    </div>
  )
}

export function LeaderboardItemDetail({
  item,
  onClose,
  onSaved,
  onFillLaunch,
  onPublish,
  onUnpublish,
}: {
  item: LeaderboardItem | null
  onClose: () => void
  onSaved: () => void
  onFillLaunch: (item: LeaderboardItem) => void
  onPublish: (ids: number[]) => void
  onUnpublish: (ids: number[]) => void
}) {
  // 仅浏览开关
  const [installable, setInstallable] = useState(true)
  // 上游展示字段覆盖（走 admin_overrides）
  const [description, setDescription] = useState("")
  const [language, setLanguage] = useState("")
  const [upstreamCategory, setUpstreamCategory] = useState("")
  const [topics, setTopics] = useState<string[]>([])
  const [useCases, setUseCases] = useState<string[]>([])
  // 运营标签
  const [labels, setLabels] = useState<string[]>([])
  // launch_spec 分字段——只有 MCP 类型要填
  const [kind, setKind] = useState("none")
  const [command, setCommand] = useState("")
  const [args, setArgs] = useState("")
  const [url, setUrl] = useState("")
  const [transport, setTransport] = useState("")
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    if (!item) return
    setInstallable(!!item.installable)
    setDescription(item.description || "")
    setLanguage(item.language || "")
    setUpstreamCategory(item.upstream_category || "")
    setTopics(item.topics || [])
    setUseCases(item.use_cases || [])
    setLabels(item.labels || [])
    const spec = (item.launch_spec || {}) as Record<string, unknown>
    setKind(String(spec.kind || "none"))
    setCommand(String(spec.command || ""))
    setArgs(Array.isArray(spec.args) ? (spec.args as string[]).join("\n") : "")
    setUrl(String(spec.url || ""))
    setTransport(String(spec.transport || ""))
  }, [item])

  if (!item) return null

  const isMcp = item.target_module === "mcp"
  const published = item.status === "published"

  const toggleLabel = (label: string) => {
    setLabels((prev) => (prev.includes(label) ? prev.filter((l) => l !== label) : [...prev, label]))
  }

  const buildSpec = (): Record<string, unknown> | undefined => {
    if (!isMcp) return undefined
    if (kind === "stdio") {
      return { kind: "stdio", command: command.trim(), args: args.split("\n").map((a) => a.trim()).filter(Boolean) }
    }
    if (kind === "remote") {
      return { kind: "remote", url: url.trim(), transport }
    }
    return { kind: "none" }
  }

  const save = async () => {
    setSaving(true)
    try {
      const spec = buildSpec()
      await updateLeaderboardItem(item.id, {
        installable,
        description: description.trim(),
        language: language.trim(),
        upstream_category: upstreamCategory.trim(),
        topics,
        use_cases: useCases,
        labels,
        ...(spec ? { launch_spec: spec } : {}),
      })
      toast.success("已保存。发布状态不变——是否上线仍需点击发布")
      onSaved()
      onClose()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "保存失败")
    } finally {
      setSaving(false)
    }
  }

  return (
    <Dialog open={!!item} onOpenChange={(open) => { if (!open) onClose() }}>
      <DialogContent className="max-h-[90vh] w-[92vw] max-w-4xl gap-0 overflow-y-auto p-0 sm:max-w-4xl">
        <DialogHeader className="border-b bg-muted/30 px-6 py-4">
          <DialogTitle className="flex items-center gap-2 pr-8 text-base">
            <span className="min-w-0 truncate">编辑：{item.repo_full_name}</span>
            {item.target_module ? (
              <Badge variant="outline" className="shrink-0 text-[10px]">{MODULE_LABELS[item.target_module]}</Badge>
            ) : null}
            {published ? (
              <Badge variant="default" className="shrink-0 gap-1 text-[10px]">
                <span className="h-1.5 w-1.5 rounded-full bg-emerald-300" />已发布
              </Badge>
            ) : (
              <Badge variant="secondary" className="shrink-0 text-[10px]">草稿</Badge>
            )}
          </DialogTitle>
        </DialogHeader>

        <div className="space-y-6 px-6 py-5">
          {/* 展示信息覆盖——仓库/热度等上游事实在卡片「信息」按钮里看，这里不重复 */}
          <section className="space-y-4">
            <SectionHeader icon={FileText} title="展示信息" hint="这些字段改了不会被下次同步冲掉；清空则回落上游原值" />
            <Field label="描述（备注）">
              <Textarea
                rows={12}
                className="min-h-56 resize-y"
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                placeholder={item.description || "(上游描述，可在此改写为中文备注)"}
              />
            </Field>
            <div className="grid gap-4 sm:grid-cols-2">
              <Field label="语言">
                <Input value={language} onChange={(e) => setLanguage(e.target.value)} placeholder={item.language || "(上游标注)"} />
              </Field>
              <Field label="上游分类">
                <Input value={upstreamCategory} onChange={(e) => setUpstreamCategory(e.target.value)} placeholder={item.upstream_category || "(上游分类)"} />
              </Field>
            </div>
            <Field
              label="关键词"
              hint="GitHub 仓库自带的 topics 关键词，如 llm / agent / rag，是搜索用的自由词，不是安装类型（安装类型看上面标题栏的徽标）"
            >
              <LeaderboardTagInput value={topics} onChange={setTopics} placeholder="输入关键词，按 Enter 添加" />
            </Field>
            <Field label="适用场景" hint="这条能用来干什么，展示在用户侧发现视图上">
              <LeaderboardTagInput value={useCases} onChange={setUseCases} placeholder="输入场景，按 Enter 添加" />
            </Field>
          </section>

          <Separator />

          {/* 仅浏览开关 + MCP 启动方式 */}
          <section className="space-y-4">
            <SectionHeader icon={Settings2} title="安装与启动方式" />
            <div className="flex items-center justify-between gap-3 rounded-lg border p-4">
              <div className="flex min-w-0 items-center gap-1 text-sm font-medium">
                仅浏览
                <Hint text="开启=资源中心不提供下载入口，发布后只渲染成跳 GitHub 的卡片给用户看；关闭=有安装入口" />
              </div>
              <Switch checked={!installable} onCheckedChange={(v) => setInstallable(!v)} />
            </div>

            {isMcp ? (
              <div className="space-y-4 rounded-lg border bg-muted/10 p-4">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-1 text-sm font-medium">
                    MCP 启动方式
                    <Hint text="MCP 条目需要可连接的启动命令或地址，上游榜单不提供，得手填或让 agent 读 README 补" />
                  </div>
                  <Button size="sm" variant="outline" onClick={() => onFillLaunch(item)}>
                    <Sparkles className="mr-1 h-3 w-3" />让 agent 补
                  </Button>
                </div>
                {item.launch_spec_status ? (
                  <div className="text-xs text-muted-foreground">当前状态：{item.launch_spec_status}</div>
                ) : null}
                {item.launch_spec_error ? (
                  <div className="text-xs text-destructive">补全错误：{item.launch_spec_error}</div>
                ) : null}
                <Field label="形态" hint="stdio=节点本地起进程；remote=连远程 HTTPS 服务">
                  <NativeSelect value={kind} onChange={(e) => setKind(e.target.value)}>
                    <NativeSelectOption value="none">未确定</NativeSelectOption>
                    <NativeSelectOption value="stdio">stdio（本地进程）</NativeSelectOption>
                    <NativeSelectOption value="remote">remote（远程服务）</NativeSelectOption>
                  </NativeSelect>
                </Field>
                {kind === "stdio" ? (
                  <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    <Field label="命令">
                      <Input value={command} onChange={(e) => setCommand(e.target.value)} placeholder="npx" />
                    </Field>
                    <Field label="参数" hint="每行一个参数，按顺序传给命令">
                      <Textarea rows={4} className="font-mono text-xs" value={args} onChange={(e) => setArgs(e.target.value)} placeholder={"-y\n@scope/server"} />
                    </Field>
                  </div>
                ) : null}
                {kind === "remote" ? (
                  <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    <Field label="URL" hint="必须是 HTTPS，非 HTTPS 会被后端丢弃">
                      <Input value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://mcp.example.com/sse" />
                    </Field>
                    <Field label="传输方式">
                      <NativeSelect value={transport} onChange={(e) => setTransport(e.target.value)}>
                        <NativeSelectOption value="">未选择</NativeSelectOption>
                        {LAUNCH_TRANSPORTS.map((t) => (
                          <NativeSelectOption key={t} value={t}>{t}</NativeSelectOption>
                        ))}
                      </NativeSelect>
                    </Field>
                  </div>
                ) : null}
                <p className="text-xs text-muted-foreground">手改后保存会把状态标记为已核对（filled）。</p>
              </div>
            ) : null}
          </section>

          <Separator />

          {/* 运营标签 */}
          <section className="space-y-3">
            <SectionHeader
              icon={Tags}
              title="运营标签"
              hint="给条目做性质标注，卡片和用户侧发现视图会显示成徽标；不参与安装逻辑，纯提醒作用"
            />
            <div className="grid gap-2 sm:grid-cols-3">
              {CURATED_LABELS.map((label) => (
                <label key={label} className="flex cursor-pointer items-center gap-2 rounded-md border p-3 text-sm">
                  <Checkbox checked={labels.includes(label)} onCheckedChange={() => toggleLabel(label)} />
                  <span className="flex min-w-0 items-center gap-1">
                    {LABEL_TEXT[label] || label}
                    <Hint text={LABEL_HINTS[label]} />
                  </span>
                </label>
              ))}
            </div>
            <Field label="自定义标签" hint="预置之外的运营标注，含义自己约定">
              <LeaderboardTagInput
                value={labels.filter((l) => !(CURATED_LABELS as readonly string[]).includes(l))}
                onChange={(next) => {
                  const curated = labels.filter((l) => (CURATED_LABELS as readonly string[]).includes(l))
                  setLabels([...new Set([...curated, ...next])])
                }}
                placeholder="输入标签，按 Enter 添加"
              />
            </Field>
          </section>
        </div>

        <DialogFooter className="flex-row justify-between gap-2 border-t bg-muted/30 px-6 py-4">
          {published ? (
            <Button variant="outline" onClick={() => { onUnpublish([item.id]); onClose() }}>撤回发布</Button>
          ) : (
            <Button variant="outline" onClick={() => { onPublish([item.id]); onClose() }}>发布</Button>
          )}
          <div className="flex gap-2">
            <Button variant="ghost" onClick={onClose}>取消</Button>
            <Button onClick={() => void save()} disabled={saving}>
              {saving ? "保存中..." : <><Save className="mr-1 h-4 w-4" />保存</>}
            </Button>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
