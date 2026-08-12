import { useCallback, useEffect, useState, type ReactNode } from "react"
import { ArrowDown, ArrowUp, CircleHelp, Plus, Save, Trash2 } from "lucide-react"
import { toast } from "sonner"

import { AdminPage } from "@/components/manager/platform-page"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { NativeSelect, NativeSelectOption } from "@/components/ui/native-select"
import { Spinner } from "@/components/ui/spinner"
import { Switch } from "@/components/ui/switch"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Textarea } from "@/components/ui/textarea"
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip"
import {
  getChannelTabConfig,
  getModelTabConfig,
  getNodeGlobalConfig,
  getRunModeConfig,
  updateChannelTabConfig,
  updateModelTabConfig,
  updateNodeGlobalConfig,
  updateRunModeConfig,
  type ChannelTabConfig,
  type ModelTabConfig,
  type NodeGlobalConfig,
  type OutputInterceptionRulesConfig,
  type RunModeConfig,
} from "@/@admin-port/api/globalConfig"
import type { ModelMetadataEntry, TokenizerRule } from "@/@admin-port/api/modelMetadata"
import type { HeaderTemplate, TestTypeDef } from "@/@admin-port/types/admin"
import {
  DEFAULT_TEST_TYPES,
  HeaderTemplatesEditor,
  RuntimeSettings,
  TestTypesEditor,
  setByPath,
  toHeaderTemplateRow,
  toRow,
  validateJson,
  type ConfigSection,
  type HeaderTemplateRow,
  type TestTypeRow,
} from "./ConfigSettingsModal"

// GitHub 相关配置已整体迁到「资源中心 → 配置」：市场仓库、节点程序版本、渠道目录
// 同步共用同一个市场仓库，配置只留一份，不再在全局配置里单开 GitHub Tab。
type TabKey = "run-mode" | "node-global" | "channels" | "output-interception" | "test-types" | "header-templates" | "models"

const TAB_LABELS: Record<TabKey, string> = {
  "run-mode": "运行模式",
  "node-global": "节点网络",
  channels: "渠道运行",
  "output-interception": "异常输出拦截",
  "test-types": "测试模板",
  "header-templates": "Header 模板",
  models: "模型配置",
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback
}

function splitLines(value: string): string[] {
  const seen = new Set<string>()
  return value
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => {
      if (!line || seen.has(line)) return false
      seen.add(line)
      return true
    })
}

function splitList(value: string): string[] {
  return value.split(/[,\n]/).map((item) => item.trim()).filter(Boolean)
}

function HelpTip({ children }: { children: ReactNode }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button type="button" className="inline-flex text-muted-foreground transition-colors hover:text-foreground" aria-label="查看说明">
          <CircleHelp className="size-3.5" />
        </button>
      </TooltipTrigger>
      <TooltipContent side="top">{children}</TooltipContent>
    </Tooltip>
  )
}

function SectionHeading({ title, description, help }: { title: string; description: string; help?: string }) {
  return (
    <div className="mb-4 flex items-start justify-between gap-3">
      <div>
        <div className="flex items-center gap-1.5"><h3 className="font-semibold">{title}</h3>{help ? <HelpTip>{help}</HelpTip> : null}</div>
        <p className="mt-1 text-xs leading-5 text-muted-foreground">{description}</p>
      </div>
    </div>
  )
}

function Field({ label, hint, children, className = "" }: {
  label: string
  hint?: string
  children: ReactNode
  className?: string
}) {
  return (
    <div className={`flex flex-col gap-1.5 ${className}`}>
      <Label>{label}</Label>
      {hint ? <p className="text-xs leading-4 text-muted-foreground">{hint}</p> : null}
      {children}
    </div>
  )
}

function TabFrame({
  description,
  loading,
  saving,
  error,
  onReload,
  onSave,
  children,
}: {
  description: string
  loading: boolean
  saving: boolean
  error: string | null
  onReload: () => void
  onSave: () => void
  children: ReactNode
}) {
  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="min-h-0 flex-1 overflow-y-auto px-6 py-5">
        <p className="mb-4 text-xs leading-5 text-muted-foreground">{description}</p>
        {error ? <Alert variant="destructive" className="mb-4"><AlertDescription>{error}</AlertDescription></Alert> : null}
        {loading ? (
          <div className="flex min-h-72 items-center justify-center"><Spinner className="size-6" /></div>
        ) : children}
      </div>
      <div className="flex shrink-0 items-center justify-end gap-2 border-t bg-background px-6 py-4">
        <Button variant="outline" disabled={loading || saving} onClick={onReload}>重新加载</Button>
        <Button disabled={loading || saving} onClick={onSave}>
          {saving ? <Spinner className="mr-2 size-4" /> : <Save className="mr-2 size-4" />}
          保存此配置
        </Button>
      </div>
    </div>
  )
}

function useConfig<T>(active: boolean, loader: () => Promise<T>) {
  const [value, setValue] = useState<T | null>(null)
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [loaded, setLoaded] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      setValue(await loader())
      setLoaded(true)
    } catch (error) {
      setError(errorMessage(error, "加载配置失败"))
    } finally {
      setLoading(false)
    }
  }, [loader])

  useEffect(() => {
    if (active && !loaded && !loading) void load()
  }, [active, load, loaded, loading])

  return { value, setValue, loading, saving, setSaving, error, setError, load }
}

const loadRunMode = () => getRunModeConfig()
const loadNodeGlobal = () => getNodeGlobalConfig()
const loadModels = () => getModelTabConfig()

function RunModeTab({ active }: { active: boolean }) {
  const state = useConfig<RunModeConfig>(active, loadRunMode)
  const save = async () => {
    if (!state.value) return
    state.setSaving(true)
    state.setError(null)
    try {
      state.setValue(await updateRunModeConfig(state.value))
      toast.success("运行模式已保存")
    } catch (error) {
      state.setError(errorMessage(error, "保存运行模式失败"))
    } finally {
      state.setSaving(false)
    }
  }
  return (
    <TabFrame description="控制服务端调试模式。修改后只保存 system.debug，不覆盖其他主配置。" loading={state.loading} saving={state.saving} error={state.error} onReload={state.load} onSave={() => void save()}>
      {state.value ? (
        <div className="max-w-3xl rounded-lg border bg-card p-5">
          <div className="flex items-start justify-between gap-6">
            <div><div className="font-medium">调试模式</div><p className="mt-1 text-sm leading-5 text-muted-foreground">启用更详细的服务端调试行为。生产环境通常应保持关闭。</p></div>
            <Switch checked={state.value.debug} onCheckedChange={(debug) => state.setValue({ debug })} />
          </div>
        </div>
      ) : null}
    </TabFrame>
  )
}

function NodeGlobalTab({ active }: { active: boolean }) {
  const state = useConfig<NodeGlobalConfig>(active, loadNodeGlobal)
  const save = async () => {
    if (!state.value) return
    state.setSaving(true)
    state.setError(null)
    try {
      state.setValue(await updateNodeGlobalConfig(state.value))
      toast.success("节点全局配置已保存并下发")
    } catch (error) {
      state.setError(errorMessage(error, "保存节点全局配置失败"))
    } finally {
      state.setSaving(false)
    }
  }
  return (
    <TabFrame description="配置全部真实节点共享的公网 IPv4/IPv6 探测地址，保存后实时下发到在线节点。" loading={state.loading} saving={state.saving} error={state.error} onReload={state.load} onSave={() => void save()}>
      {state.value ? <>
        <Alert className="mb-5"><AlertDescription>每个地址族建议配置至少 3 个不同 HTTP(S) 网站。节点串行访问，多个网站返回同一地址后才确认。一行一个 URL，留空表示禁用对应地址族探测。</AlertDescription></Alert>
        <div className="grid gap-5 lg:grid-cols-2">
          <Field label="IPv4 获取地址"><Textarea className="min-h-80 resize-y font-mono text-xs leading-5" value={(state.value.ipv4_urls ?? []).join("\n")} onChange={(event) => state.setValue((current) => current ? { ...current, ipv4_urls: splitLines(event.target.value) } : current)} /></Field>
          <Field label="IPv6 获取地址"><Textarea className="min-h-80 resize-y font-mono text-xs leading-5" value={(state.value.ipv6_urls ?? []).join("\n")} onChange={(event) => state.setValue((current) => current ? { ...current, ipv6_urls: splitLines(event.target.value) } : current)} /></Field>
        </div>
        <p className="mt-4 text-xs text-muted-foreground">当前配置版本：{String(state.value.revision || 0)}</p>
      </> : null}
    </TabFrame>
  )
}

function channelRuntime(config: ChannelTabConfig): Record<string, unknown> {
  return {
    model_refresh: config.scheduled.model_refresh,
    message_delete: config.scheduled.message_delete,
    retry: config.retry,
    stream: config.stream,
    rate_limit: config.rate_limit,
  }
}

function serializeTestRows(rows: TestTypeRow[]): TestTypeDef[] {
  const seen = new Set<string>()
  return rows.map((row) => {
    const key = row.key.trim()
    if (!key) throw new Error("测试类型的 key 不能为空")
    if (!/^[a-z0-9_]+$/.test(key)) throw new Error(`「${key}」的 key 只能使用小写英文、数字或下划线`)
    if (seen.has(key)) throw new Error(`测试类型 key 重复：${key}`)
    seen.add(key)
    const messages = validateJson(row.messagesText, "array")
    if (!messages.valid) throw new Error(`「${key}」的 messages 无效：${messages.message}`)
    const body = validateJson(row.bodyText, "object")
    if (!body.valid) throw new Error(`「${key}」的 body 无效：${body.message}`)
    return { key, label: row.label.trim() || key, operation: row.operation || null, messages: JSON.parse(row.messagesText || "[]"), body: JSON.parse(row.bodyText || "{}") }
  })
}

function serializeHeaderRows(rows: HeaderTemplateRow[]): HeaderTemplate[] {
  const ids = new Set<string>()
  return rows.map((row) => {
    const id = row.id.trim()
    const name = row.name.trim()
    if (!id || !name) throw new Error("Header 模板的 ID 和名称不能为空")
    if (ids.has(id)) throw new Error(`Header 模板 ID 重复：${id}`)
    ids.add(id)
    const headers: Record<string, string> = {}
    const keys = new Set<string>()
    for (const header of row.headers) {
      const key = header.key.trim()
      if (!key && !header.value.trim()) continue
      if (!key) throw new Error(`模板「${name}」存在未填写名称的 Header`)
      if (keys.has(key.toLowerCase())) throw new Error(`模板「${name}」的 Header 重复：${key}`)
      keys.add(key.toLowerCase())
      headers[key] = header.value
    }
    return { id, name, headers }
  })
}

const DEFAULT_OUTPUT_INTERCEPTION_RULES: OutputInterceptionRulesConfig = {
  enabled: false,
  rules: [{ name: "No response requested", enabled: true, match_type: "regex", pattern: "No response requested\\.?" }],
}

function isValidRegex(pattern: string): boolean {
  try { new RegExp(pattern); return true } catch { return false }
}

function OutputInterceptionTable({
  value,
  onChange,
}: {
  value: OutputInterceptionRulesConfig | undefined
  onChange: (next: OutputInterceptionRulesConfig) => void
}) {
  const current = value ?? DEFAULT_OUTPUT_INTERCEPTION_RULES
  const rules = current.rules ?? []
  const patchRule = (index: number, patch: Partial<OutputInterceptionRulesConfig["rules"][number]>) =>
    onChange({ ...current, rules: rules.map((rule, i) => (i === index ? { ...rule, ...patch } : rule)) })
  const addRule = () =>
    onChange({ ...current, rules: [...rules, { name: `规则 ${rules.length + 1}`, enabled: true, match_type: "regex", pattern: "" }] })
  const removeRule = (index: number) =>
    onChange({ ...current, rules: rules.filter((_, i) => i !== index) })

  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-start justify-between gap-4 rounded-lg border bg-card p-4">
        <div>
          <div className="flex items-center gap-1.5 font-medium">启用异常输出拦截<HelpTip>整体关闭后保留规则配置，但所有规则均不参与响应匹配。</HelpTip></div>
          <p className="mt-1 text-xs leading-5 text-muted-foreground">命中规则的响应不会返回给客户端，而是标记当前候选失败并切换账号或渠道。</p>
        </div>
        <Switch checked={current.enabled} onCheckedChange={(checked) => onChange({ ...current, enabled: checked })} />
      </div>

      <div className="overflow-hidden rounded-lg border bg-card">
        <Table>
          <TableHeader>
            <TableRow className="bg-muted/40 hover:bg-muted/40">
              <TableHead className="w-20"><span className="inline-flex items-center gap-1">启用<HelpTip>单独停用此规则，不影响其他规则。</HelpTip></span></TableHead>
              <TableHead className="min-w-44">规则名称</TableHead>
              <TableHead className="w-32">匹配方式</TableHead>
              <TableHead className="min-w-80"><span className="inline-flex items-center gap-1">匹配内容<HelpTip>正则使用 Python 正则语法；文本匹配为大小写敏感的字面子串匹配。</HelpTip></span></TableHead>
              <TableHead className="w-16 text-right">操作</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {rules.map((rule, index) => {
              const matchType = rule.match_type ?? "regex"
              const invalid = matchType === "regex" && rule.pattern.trim() !== "" && !isValidRegex(rule.pattern)
              return (
                <TableRow key={index}>
                  <TableCell><Switch checked={rule.enabled} onCheckedChange={(checked) => patchRule(index, { enabled: checked })} /></TableCell>
                  <TableCell><Input value={rule.name} placeholder="例如：空响应占位符" onChange={(event) => patchRule(index, { name: event.target.value })} /></TableCell>
                  <TableCell>
                    <NativeSelect value={matchType} onChange={(event) => patchRule(index, { match_type: event.target.value as "regex" | "text" })}>
                      <NativeSelectOption value="regex">正则表达式</NativeSelectOption>
                      <NativeSelectOption value="text">字面文本</NativeSelectOption>
                    </NativeSelect>
                  </TableCell>
                  <TableCell className="whitespace-normal">
                    <Input className={`font-mono ${invalid ? "border-destructive" : ""}`} value={rule.pattern} placeholder={matchType === "regex" ? "例如 (?i)^No response requested\\.?$" : "例如 No response requested."} onChange={(event) => patchRule(index, { pattern: event.target.value })} />
                    {invalid ? <p className="mt-1 text-xs text-destructive">正则表达式无效</p> : null}
                  </TableCell>
                  <TableCell className="text-right"><Button variant="ghost" size="icon-sm" className="text-destructive" title="删除规则" onClick={() => removeRule(index)}><Trash2 /></Button></TableCell>
                </TableRow>
              )
            })}
          </TableBody>
        </Table>
        {rules.length === 0 ? <div className="border-t p-10 text-center text-sm text-muted-foreground">暂无拦截规则，点击下方按钮添加。</div> : null}
      </div>
      <div><Button variant="outline" size="sm" onClick={addRule}><Plus className="mr-2 size-4" />新增规则</Button></div>
    </div>
  )
}

function ChannelsTab({ active }: { active: boolean }) {
  const [config, setConfig] = useState<ChannelTabConfig | null>(null)
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [loaded, setLoaded] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      setConfig(await getChannelTabConfig())
      setLoaded(true)
    } catch (error) {
      setError(errorMessage(error, "加载渠道运行配置失败"))
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { if (active && !loaded && !loading) void load() }, [active, load, loaded, loading])

  const updateRuntime = (path: string, value: unknown) => setConfig((current) => {
    if (!current) return current
    const next = setByPath(channelRuntime(current), path, value)
    return {
      ...current,
      scheduled: { model_refresh: next.model_refresh as ChannelTabConfig["scheduled"]["model_refresh"], message_delete: next.message_delete as ChannelTabConfig["scheduled"]["message_delete"] },
      retry: next.retry as ChannelTabConfig["retry"],
      stream: next.stream as ChannelTabConfig["stream"],
      rate_limit: next.rate_limit as ChannelTabConfig["rate_limit"],
    }
  })

  const save = async () => {
    if (!config) return
    setSaving(true)
    setError(null)
    try {
      await updateChannelTabConfig({ scheduled: config.scheduled, retry: config.retry, stream: config.stream, rate_limit: config.rate_limit })
      toast.success("渠道运行配置已保存")
      await load()
    } catch (error) {
      setError(errorMessage(error, "保存渠道运行配置失败"))
    } finally {
      setSaving(false)
    }
  }

  return (
    <TabFrame description="配置渠道请求的定时任务、全局重试、账号冷却和流式响应质量判定。" loading={loading} saving={saving} error={error} onReload={load} onSave={() => void save()}>
      {config ? <div className="flex flex-col gap-5">
        <Alert><AlertDescription>这些参数直接影响请求调度。测试请求模板、Header 模板和异常输出规则已分别拆到右侧独立页面。</AlertDescription></Alert>
        <SectionHeading title="运行参数" description="定时任务、失败重试、账号冷却和流式响应质量判定。" help="调整前请确认重试次数和冷却范围，避免放大上游请求或过早冻结账号。" />
        <RuntimeSettings sections={["scheduled", "retry", "stream"] as ConfigSection[]} config={channelRuntime(config)} onChange={updateRuntime} />
      </div> : null}
    </TabFrame>
  )
}

function TestTemplatesTab({ active }: { active: boolean }) {
  const state = useConfig<ChannelTabConfig>(active, getChannelTabConfig)
  const [rows, setRows] = useState<TestTypeRow[]>([])
  const [selected, setSelected] = useState(0)

  useEffect(() => {
    if (!state.value) return
    const types = state.value.account_test.types?.length ? state.value.account_test.types : DEFAULT_TEST_TYPES
    setRows(types.map(toRow))
    setSelected(0)
  }, [state.value])

  const update = (index: number, patch: Partial<TestTypeRow>) => setRows((current) => current.map((row, rowIndex) => rowIndex === index ? { ...row, ...patch } : row))
  const add = () => { setRows((current) => [...current, { key: "", label: "", operation: "", messagesText: "[\n  { \"role\": \"user\", \"content\": \"hi\" }\n]", bodyText: "{}" }]); setSelected(rows.length) }
  const remove = (index: number) => { setRows((current) => current.filter((_, rowIndex) => rowIndex !== index)); setSelected((value) => Math.max(0, Math.min(value, rows.length - 2))) }

  const save = async () => {
    let types: TestTypeDef[]
    try { types = serializeTestRows(rows) } catch (error) { state.setError(errorMessage(error, "测试模板校验失败")); return }
    state.setSaving(true)
    state.setError(null)
    try {
      await updateChannelTabConfig({ account_test: { types } })
      toast.success("测试模板已保存")
      await state.load()
    } catch (error) {
      state.setError(errorMessage(error, "保存测试模板失败"))
    } finally {
      state.setSaving(false)
    }
  }

  return (
    <TabFrame description="维护账号测试页面可选择的请求模板，包括消息、工具调用、思考和媒体生成测试。" loading={state.loading} saving={state.saving} error={state.error} onReload={state.load} onSave={() => void save()}>
      {state.value ? <div className="flex h-[calc(94vh-180px)] min-h-[520px] flex-col gap-4">
        <Alert><AlertDescription>每个模板定义一次账号测试请求。自定义模板按 messages 与 body 原样构造，标识 key 必须唯一。</AlertDescription></Alert>
        <div className="min-h-0 flex-1"><TestTypesEditor rows={rows} selectedIdx={selected} onSelect={setSelected} onUpdate={update} onAdd={add} onRemove={remove} onReset={() => { setRows(DEFAULT_TEST_TYPES.map(toRow)); setSelected(0) }} /></div>
      </div> : null}
    </TabFrame>
  )
}

function HeaderTemplatesTab({ active }: { active: boolean }) {
  const state = useConfig<ChannelTabConfig>(active, getChannelTabConfig)
  const [rows, setRows] = useState<HeaderTemplateRow[]>([])
  const [selected, setSelected] = useState(0)

  useEffect(() => {
    if (!state.value) return
    setRows(state.value.header_templates.map(toHeaderTemplateRow))
    setSelected(0)
  }, [state.value])

  const update = (index: number, patch: Partial<HeaderTemplateRow>) => setRows((current) => current.map((row, rowIndex) => rowIndex === index ? { ...row, ...patch } : row))
  const add = () => { setRows((current) => [...current, { id: `template-${current.length + 1}`, name: "", headers: [{ key: "", value: "" }] }]); setSelected(rows.length) }
  const remove = (index: number) => { setRows((current) => current.filter((_, rowIndex) => rowIndex !== index)); setSelected((value) => Math.max(0, Math.min(value, rows.length - 2))) }

  const save = async () => {
    let templates: HeaderTemplate[]
    try { templates = serializeHeaderRows(rows) } catch (error) { state.setError(errorMessage(error, "Header 模板校验失败")); return }
    state.setSaving(true)
    state.setError(null)
    try {
      await updateChannelTabConfig({ header_templates: templates })
      toast.success("Header 模板已保存并同步到运行时")
      await state.load()
    } catch (error) {
      state.setError(errorMessage(error, "保存 Header 模板失败"))
    } finally {
      state.setSaving(false)
    }
  }

  return (
    <TabFrame description="集中维护渠道协议可引用的出站 Header 模板和请求级变量。" loading={state.loading} saving={state.saving} error={state.error} onReload={state.load} onSave={() => void save()}>
      {state.value ? <div className="flex h-[calc(94vh-180px)] min-h-[520px] flex-col gap-4">
        <Alert><AlertDescription>渠道协议保存的是模板 ID。修改模板 ID 后，需要在受影响的渠道协议中重新选择模板。</AlertDescription></Alert>
        <div className="min-h-0 flex-1"><HeaderTemplatesEditor rows={rows} selectedIdx={selected} onSelect={setSelected} onUpdate={update} onAdd={add} onRemove={remove} /></div>
      </div> : null}
    </TabFrame>
  )
}

function OutputInterceptionTab({ active }: { active: boolean }) {
  const state = useConfig<ChannelTabConfig>(active, getChannelTabConfig)
  const rules = state.value?.retry.output_interception_rules ?? DEFAULT_OUTPUT_INTERCEPTION_RULES
  const setRules = (next: OutputInterceptionRulesConfig) => state.setValue((current) => current ? {
    ...current,
    retry: { ...current.retry, output_interception_rules: next },
  } : current)

  const save = async () => {
    if (!state.value) return
    for (const [index, rule] of rules.rules.entries()) {
      if (!rule.name.trim()) { state.setError(`第 ${index + 1} 条规则名称不能为空`); return }
      if (!rule.pattern.trim()) { state.setError(`第 ${index + 1} 条规则匹配内容不能为空`); return }
      if ((rule.match_type ?? "regex") === "regex" && !isValidRegex(rule.pattern)) {
        state.setError(`第 ${index + 1} 条规则不是有效正则表达式`)
        return
      }
    }
    state.setSaving(true)
    state.setError(null)
    try {
      await updateChannelTabConfig({ retry: { ...state.value.retry, output_interception_rules: rules } })
      toast.success("异常输出拦截规则已保存并热更新")
      await state.load()
    } catch (error) {
      state.setError(errorMessage(error, "保存异常输出拦截规则失败"))
    } finally {
      state.setSaving(false)
    }
  }

  return (
    <TabFrame description="识别上游返回的无效占位内容。命中后不会把该响应交给客户端，而是切换候选账号或渠道继续重试。" loading={state.loading} saving={state.saving} error={state.error} onReload={state.load} onSave={() => void save()}>
      {state.value ? <div className="flex flex-col gap-4">
        <Alert><AlertDescription>规则按响应完整文本匹配，支持跨流式分片。正则适合格式变化的内容，字面文本适合精确的固定占位符。配置保存后会通过 Pub/Sub 同步到其他实例。</AlertDescription></Alert>
        <OutputInterceptionTable value={rules} onChange={setRules} />
      </div> : null}
    </TabFrame>
  )
}

function ModelsTab({ active }: { active: boolean }) {
  const state = useConfig<ModelTabConfig>(active, loadModels)
  const config = state.value
  const patchThinking = (patch: Partial<ModelTabConfig["thinking"]>) => state.setValue((current) => current ? { ...current, thinking: { ...current.thinking, ...patch } } : current)
  const patchRule = (index: number, patch: Partial<TokenizerRule>) => state.setValue((current) => current ? { ...current, tokenizer_rules: current.tokenizer_rules.map((rule, ruleIndex) => ruleIndex === index ? { ...rule, ...patch } : rule) } : current)
  const moveRule = (index: number, direction: -1 | 1) => state.setValue((current) => {
    if (!current) return current
    const target = index + direction
    if (target < 0 || target >= current.tokenizer_rules.length) return current
    const rules = [...current.tokenizer_rules]
    ;[rules[index], rules[target]] = [rules[target], rules[index]]
    return { ...current, tokenizer_rules: rules }
  })
  const patchDefault = (patch: Partial<ModelMetadataEntry>) => state.setValue((current) => current ? { ...current, default_metadata: { ...(current.default_metadata || {}), ...patch } } : current)

  const save = async () => {
    if (!config) return
    for (const [index, rule] of config.tokenizer_rules.entries()) {
      if (!rule.pattern.trim()) { state.setError(`第 ${index + 1} 条 Token 规则缺少匹配表达式`); return }
      try { new RegExp(rule.pattern) } catch { state.setError(`第 ${index + 1} 条 Token 规则不是有效正则表达式`); return }
    }
    state.setSaving(true)
    state.setError(null)
    try {
      await updateModelTabConfig(config)
      toast.success("模型配置已保存")
      await state.load()
    } catch (error) {
      state.setError(errorMessage(error, "保存模型配置失败"))
    } finally {
      state.setSaving(false)
    }
  }

  return (
    <TabFrame description="管理全局思考体系、推理厂商、Token 估算规则与默认模型元数据。" loading={state.loading} saving={state.saving} error={state.error} onReload={state.load} onSave={() => void save()}>
      {config ? <div className="flex flex-col gap-5">
        <section className="rounded-lg border bg-card p-5">
          <h3 className="font-semibold">推理与思考</h3>
          <p className="mt-1 text-xs text-muted-foreground">控制思考参数处理和模拟客户端缺省值。</p>
          <div className="mt-4 grid gap-4 lg:grid-cols-2">
            <div className="flex items-start justify-between rounded-lg border p-4"><div><div className="font-medium">启用全局思考体系</div><p className="mt-1 text-xs text-muted-foreground">按模型能力处理 thinking 与 reasoning 参数。</p></div><Switch checked={config.thinking.thinking_global_enabled} onCheckedChange={(value) => patchThinking({ thinking_global_enabled: value })} /></div>
            <div className="rounded-lg border p-4"><div className="font-medium">模拟客户端默认值</div><div className="mt-3 grid gap-3 sm:grid-cols-2"><Field label="默认推理强度"><NativeSelect value={config.thinking.simulated_client_defaults?.reasoning_effort || ""} onChange={(event) => patchThinking({ simulated_client_defaults: { ...config.thinking.simulated_client_defaults, reasoning_effort: event.target.value, auto_search: config.thinking.simulated_client_defaults?.auto_search === true } })}><NativeSelectOption value="">不设置</NativeSelectOption><NativeSelectOption value="low">低</NativeSelectOption><NativeSelectOption value="medium">中</NativeSelectOption><NativeSelectOption value="high">高</NativeSelectOption><NativeSelectOption value="xhigh">极高</NativeSelectOption></NativeSelect></Field><label className="flex cursor-pointer items-center gap-2 self-end rounded-md border px-3 py-2 text-sm"><Checkbox checked={config.thinking.simulated_client_defaults?.auto_search === true} onCheckedChange={(value) => patchThinking({ simulated_client_defaults: { ...config.thinking.simulated_client_defaults, reasoning_effort: config.thinking.simulated_client_defaults?.reasoning_effort || "", auto_search: value === true } })} />默认开启搜索</label></div></div>
          </div>
          <div className="mt-4 rounded-lg border p-4"><div className="font-medium">推理模型厂商</div><p className="mt-1 text-xs text-muted-foreground">选择需要启用推理能力识别的模型厂商。</p><div className="mt-3 flex flex-wrap gap-2">{config.owned_by_options.map((ownedBy) => { const checked = config.thinking.reasoning_owned_by.includes(ownedBy); return <label key={ownedBy} className={`flex cursor-pointer items-center gap-2 rounded-full border px-3 py-1.5 text-xs ${checked ? "border-primary bg-primary/10 text-primary" : ""}`}><Checkbox checked={checked} onCheckedChange={() => patchThinking({ reasoning_owned_by: checked ? config.thinking.reasoning_owned_by.filter((item) => item !== ownedBy) : [...config.thinking.reasoning_owned_by, ownedBy] })} />{ownedBy}</label> })}</div></div>
        </section>

        <section className="rounded-lg border bg-card p-5">
          <div className="mb-4 flex items-start justify-between gap-3"><div><h3 className="font-semibold">Token 估算规则</h3><p className="mt-1 text-xs text-muted-foreground">从上到下按模型 ID 正则匹配。</p></div><Button variant="outline" size="sm" onClick={() => state.setValue({ ...config, tokenizer_rules: [...config.tokenizer_rules, { name: `规则 ${config.tokenizer_rules.length + 1}`, enabled: true, pattern: "", type: "chars", chars_per_token: 2 }] })}><Plus className="mr-2 size-4" />新增规则</Button></div>
          <div className="flex flex-col gap-3">{config.tokenizer_rules.map((rule, index) => <div key={index} className="rounded-lg border p-4"><div className="mb-3 flex items-center justify-between"><label className="flex items-center gap-2 text-sm"><Checkbox checked={rule.enabled} onCheckedChange={(value) => patchRule(index, { enabled: value === true })} />优先级 {index + 1}</label><div className="flex gap-1"><Button variant="ghost" size="icon-sm" disabled={index === 0} title="上移" onClick={() => moveRule(index, -1)}><ArrowUp /></Button><Button variant="ghost" size="icon-sm" disabled={index === config.tokenizer_rules.length - 1} title="下移" onClick={() => moveRule(index, 1)}><ArrowDown /></Button><Button variant="ghost" size="icon-sm" className="text-destructive" title="删除" onClick={() => state.setValue({ ...config, tokenizer_rules: config.tokenizer_rules.filter((_, ruleIndex) => ruleIndex !== index) })}><Trash2 /></Button></div></div><div className="grid gap-3 lg:grid-cols-4"><Field label="规则名称"><Input value={rule.name} onChange={(event) => patchRule(index, { name: event.target.value })} /></Field><Field label="模型匹配正则"><Input className="font-mono" value={rule.pattern} placeholder="例如 ^gpt-" onChange={(event) => patchRule(index, { pattern: event.target.value })} /></Field><Field label="分词方式"><NativeSelect value={rule.type} onChange={(event) => patchRule(index, { type: event.target.value as TokenizerRule["type"] })}><NativeSelectOption value="chars">按字符估算</NativeSelectOption><NativeSelectOption value="tiktoken">tiktoken</NativeSelectOption></NativeSelect></Field>{rule.type === "tiktoken" ? <Field label="编码器"><NativeSelect value={rule.encoding || "cl100k_base"} onChange={(event) => patchRule(index, { encoding: event.target.value })}><NativeSelectOption value="cl100k_base">cl100k_base</NativeSelectOption><NativeSelectOption value="o200k_base">o200k_base</NativeSelectOption></NativeSelect></Field> : <Field label="每 Token 字符数"><Input type="number" min="0.1" step="0.1" value={String(rule.chars_per_token ?? 2)} onChange={(event) => patchRule(index, { chars_per_token: Number(event.target.value) })} /></Field>}</div></div>)}{config.tokenizer_rules.length === 0 ? <div className="rounded-lg border border-dashed p-8 text-center text-sm text-muted-foreground">暂无自定义规则，将使用系统默认估算。</div> : null}</div>
        </section>

        <section className="rounded-lg border bg-card p-5">
          <h3 className="font-semibold">默认模型元数据</h3><p className="mt-1 text-xs text-muted-foreground">未单独配置元数据的模型使用这些默认值。</p>
          <div className="mt-4 grid gap-4 lg:grid-cols-3">
            <Field label="名称"><Input value={config.default_metadata?.name || ""} onChange={(event) => patchDefault({ name: event.target.value })} /></Field>
            <Field label="所属厂商"><Input value={config.default_metadata?.owned_by || ""} onChange={(event) => patchDefault({ owned_by: event.target.value })} /></Field>
            <Field label="对象类型"><Input value={config.default_metadata?.object || "model"} onChange={(event) => patchDefault({ object: event.target.value })} /></Field>
            <Field label="最大上下文 Token"><Input type="number" value={config.default_metadata?.max_context_tokens ?? ""} onChange={(event) => patchDefault({ max_context_tokens: event.target.value ? Number(event.target.value) : undefined })} /></Field>
            <Field label="最大输出 Token"><Input type="number" value={config.default_metadata?.max_tokens ?? ""} onChange={(event) => patchDefault({ max_tokens: event.target.value ? Number(event.target.value) : undefined })} /></Field>
            <Field label="图标 URL"><Input value={config.default_metadata?.icon_url || ""} onChange={(event) => patchDefault({ icon_url: event.target.value })} /></Field>
            <Field label="输入模态" hint="逗号分隔，例如 text,image"><Input value={(config.default_metadata?.input_modalities || []).join(", ")} onChange={(event) => patchDefault({ input_modalities: splitList(event.target.value) })} /></Field>
            <Field label="输出模态" hint="逗号分隔，例如 text,image"><Input value={(config.default_metadata?.output_modalities || []).join(", ")} onChange={(event) => patchDefault({ output_modalities: splitList(event.target.value) })} /></Field>
            <div className="flex flex-wrap items-end gap-4"><label className="flex items-center gap-2 text-sm"><Checkbox checked={config.default_metadata?.function_calling === true} onCheckedChange={(value) => patchDefault({ function_calling: value === true })} />函数调用</label><label className="flex items-center gap-2 text-sm"><Checkbox checked={config.default_metadata?.auto_thinking === true} onCheckedChange={(value) => patchDefault({ auto_thinking: value === true })} />自动思考</label><label className="flex items-center gap-2 text-sm"><Checkbox checked={config.default_metadata?.auto_search === true} onCheckedChange={(value) => patchDefault({ auto_search: value === true })} />自动搜索</label></div>
          </div>
        </section>
      </div> : null}
    </TabFrame>
  )
}

export function GlobalConfig({ open, onOpenChange }: { open?: boolean; onOpenChange?: (open: boolean) => void }) {
  const [active, setActive] = useState<TabKey>("run-mode")
  const contents = (
    <TooltipProvider>
      <Tabs orientation="vertical" value={active} onValueChange={(value) => setActive(value as TabKey)} className="flex min-h-0 flex-1 flex-row gap-0">
        <div className="min-w-0 flex-1 overflow-hidden">
          <TabsContent value="run-mode" className="mt-0 h-full min-h-0 overflow-hidden"><RunModeTab active={active === "run-mode"} /></TabsContent>
          <TabsContent value="node-global" className="mt-0 h-full min-h-0 overflow-hidden"><NodeGlobalTab active={active === "node-global"} /></TabsContent>
          <TabsContent value="channels" className="mt-0 h-full min-h-0 overflow-hidden"><ChannelsTab active={active === "channels"} /></TabsContent>
          <TabsContent value="output-interception" className="mt-0 h-full min-h-0 overflow-hidden"><OutputInterceptionTab active={active === "output-interception"} /></TabsContent>
          <TabsContent value="test-types" className="mt-0 h-full min-h-0 overflow-hidden"><TestTemplatesTab active={active === "test-types"} /></TabsContent>
          <TabsContent value="header-templates" className="mt-0 h-full min-h-0 overflow-hidden"><HeaderTemplatesTab active={active === "header-templates"} /></TabsContent>
          <TabsContent value="models" className="mt-0 h-full min-h-0 overflow-hidden"><ModelsTab active={active === "models"} /></TabsContent>
        </div>
        <aside className="w-52 shrink-0 border-l bg-muted/20 p-3">
          <p className="px-3 pb-2 text-xs font-medium text-muted-foreground">配置分类</p>
          <TabsList variant="line" className="h-auto w-full items-stretch justify-start gap-1 bg-transparent p-0">
            {(Object.keys(TAB_LABELS) as TabKey[]).map((key) => <TabsTrigger key={key} value={key} className="min-h-10 w-full flex-none justify-start px-3 py-2.5 text-left">{TAB_LABELS[key]}</TabsTrigger>)}
          </TabsList>
        </aside>
      </Tabs>
    </TooltipProvider>
  )

  if (open === undefined) return <AdminPage>{contents}</AdminPage>
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex h-[94vh] max-h-[94vh] flex-col gap-0 overflow-hidden p-0" style={{ width: "96vw", maxWidth: 1500 }}>
        <DialogHeader className="shrink-0 border-b px-6 py-4"><DialogTitle>全局配置</DialogTitle></DialogHeader>
        {contents}
      </DialogContent>
    </Dialog>
  )
}

export default GlobalConfig
