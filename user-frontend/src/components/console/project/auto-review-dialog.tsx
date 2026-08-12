import type { DomainProject } from "@/api/Api"
import { listAvailableMcp, type AvailableMcpItem } from "@/api/agentClient"
import { fetchGatewayModels, listParentKeys, type GatewayModelOption, type ParentKeyItem } from "@/api/editorClient"
import {
  getProjectWebhook,
  getProjectWebhookStatus,
  listProjectReviewNodes,
  listReviewFrameworks,
  resyncProjectWebhookCallback,
  saveProjectWebhook,
  type ProjectWebhookConfig,
  type ReviewEventSummary,
  type ReviewFrameworkInfo,
  type ReviewNodeInfo,
} from "@/api/reviewClient"
import {
  EditorResourcePicker,
  type ItemState,
  type ResourceItem,
} from "@/components/console/editor/resource-picker"
import { ProjectPromptSelector } from "@/components/console/editor/project-prompt-selector"
import { useMarketSpecMappers } from "@/components/console/editor/use-market-specs"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible"
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { RadioGroup, RadioGroupItem } from "@/components/ui/radio-group"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { Hint, NumberField, SearchSelect } from "@/components/console/task/task-form-fields"
import {
  fetchPluginListingWithMarket,
  fetchSkillListingWithMarket,
  type PluginListingItem,
  type SkillListingItem,
} from "@/lib/agent-resources-api"
import { IconLoader, IconRefresh, IconViewfinder } from "@tabler/icons-react"
import { useCallback, useEffect, useMemo, useState } from "react"
import { useTranslation } from "react-i18next"
import { toast } from "sonner"

const DEFAULT_FRAMEWORK = "open_code_review_delegate"
type ConfigEntry = Record<string, unknown>

// 执行客户端全集。是否可选由框架的 supported_editors 决定：不支持的仍然显示，
// 但禁用并给出原因（Codex 缺少可预注册的 installation_id）。
const ALL_PROVIDERS: Array<{ value: string; label: string }> = [
  { value: "claude", label: "Claude Code" },
  { value: "opencode", label: "OpenCode" },
  { value: "gemini", label: "Gemini CLI" },
  { value: "codex", label: "Codex" },
]

/** epoch 秒 → yyyy-MM-dd（本地）供 date input 使用；空返回 ""。 */
function epochToDateInput(epoch?: number | null): string {
  if (!epoch) return ""
  const d = new Date(epoch * 1000)
  if (Number.isNaN(d.getTime())) return ""
  const pad = (n: number) => String(n).padStart(2, "0")
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}

/** yyyy-MM-dd → 当日 23:59:59 的 epoch 秒；空返回 null（永不过期/继承父）。 */
function dateInputToEpoch(value: string): number | null {
  if (!value) return null
  const d = new Date(`${value}T23:59:59`)
  const epoch = Math.floor(d.getTime() / 1000)
  return Number.isFinite(epoch) ? epoch : null
}

interface AutoReviewDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  project?: DomainProject
  onSuccess?: () => void
}

export default function AutoReviewDialog({
  open,
  onOpenChange,
  project,
  onSuccess,
}: AutoReviewDialogProps) {
  const { t } = useTranslation()
  const [config, setConfig] = useState<ProjectWebhookConfig | null>(null)
  const [reviewNodes, setReviewNodes] = useState<ReviewNodeInfo[]>([])
  const [parentKeys, setParentKeys] = useState<ParentKeyItem[]>([])
  const [models, setModels] = useState<GatewayModelOption[]>([])
  const [frameworks, setFrameworks] = useState<ReviewFrameworkInfo[]>([])
  const [events, setEvents] = useState<ReviewEventSummary[]>([])
  const [inflight, setInflight] = useState(0)
  // 默认值：启用自动 Review=开、仅保留最新事件=关（产品最终口径）。
  const [enabled, setEnabled] = useState(true)
  const [framework, setFramework] = useState(DEFAULT_FRAMEWORK)
  const [provider, setProvider] = useState("claude")
  const [reviewAuto, setReviewAuto] = useState(false)
  const [nodeIds, setNodeIds] = useState<string[]>([])
  const [skills, setSkills] = useState<ConfigEntry[]>([])
  const [mcp, setMcp] = useState<ConfigEntry[]>([])
  const [plugins, setPlugins] = useState<ConfigEntry[]>([])
  const [availableMcp, setAvailableMcp] = useState<AvailableMcpItem[]>([])
  const [availableSkills, setAvailableSkills] = useState<SkillListingItem[]>([])
  const [availablePlugins, setAvailablePlugins] = useState<PluginListingItem[]>([])
  const [modelId, setModelId] = useState("")
  const [promptId, setPromptId] = useState("")
  const [apiKeyId, setApiKeyId] = useState<number | null>(null)
  const [maxRequests, setMaxRequests] = useState("")
  const [maxTokens, setMaxTokens] = useState("")
  // Per-review rate-limit fields. Empty = unlimited for that metric.
  const [requestsPerMinute, setRequestsPerMinute] = useState("")
  const [requestsPer5h, setRequestsPer5h] = useState("")
  const [requestsPerDay, setRequestsPerDay] = useState("")
  const [requestsPerWeek, setRequestsPerWeek] = useState("")
  const [tokensPerMinute, setTokensPerMinute] = useState("")
  const [tokensPerDay, setTokensPerDay] = useState("")
  const [tokensPerWeek, setTokensPerWeek] = useState("")
  const [concurrentRequests, setConcurrentRequests] = useState("")
  const [maxIps, setMaxIps] = useState("")
  const [ipWindowSeconds, setIpWindowSeconds] = useState(3600)
  // Per-review child-key expiry. Empty = inherit parent's.
  const [expiresAt, setExpiresAt] = useState("")
  const [latestOnly, setLatestOnly] = useState(false)
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [resyncing, setResyncing] = useState(false)
  const [creatingWebhook, setCreatingWebhook] = useState(false)
  const { mapSkillItem, mapPluginItem, skillItemState, pluginItemState } = useMarketSpecMappers(
    availableSkills,
    availablePlugins,
  )

  // The webhook must exist before review can be configured — POST creates it,
  // PATCH updates it. `exists` drives the button label and gate.
  const exists = Boolean(config?.id)

  const load = useCallback(async () => {
    if (!project?.id) return
    setLoading(true)
    try {
      const [saved, frameworkList, keys, modelList, status, mcpList, skillList, pluginList] = await Promise.all([
        getProjectWebhook(project.id),
        listReviewFrameworks(project.id).catch(() => ({ frameworks: [] as ReviewFrameworkInfo[] })),
        listParentKeys().catch(() => []),
        fetchGatewayModels(),
        getProjectWebhookStatus(project.id).catch(() => null),
        listAvailableMcp().catch(() => ({ builtin: [], admin: [], upstream: [] })),
        fetchSkillListingWithMarket().catch(() => [] as SkillListingItem[]),
        fetchPluginListingWithMarket().catch(() => [] as PluginListingItem[]),
      ])
      setConfig(saved)
      setFrameworks(frameworkList.frameworks)
      setParentKeys(keys)
      setModels(modelList)
      setAvailableMcp([...mcpList.builtin, ...mcpList.admin, ...mcpList.upstream])
      setAvailableSkills(skillList)
      setAvailablePlugins(pluginList)
      setEvents(status?.events || [])
      setInflight(status?.inflight || 0)
      setFramework(saved?.review_framework || DEFAULT_FRAMEWORK)
      // 默认：启用自动 Review = 开；仅保留最新事件 = 关。已有保存值时沿用行内状态。
      setEnabled(saved ? Boolean(saved.review_enabled) : true)
      setProvider(saved?.review_provider || "claude")
      setReviewAuto(Boolean(saved?.review_auto))
      setNodeIds(list(saved?.review_node_ids))
      setSkills(saved?.review_skill_config || [])
      setMcp(saved?.review_mcp_config || [])
      setPlugins(saved?.review_plugin_config || [])
      setModelId(saved?.review_model_id || "")
      setPromptId(saved?.review_prompt_id || "")
      setApiKeyId(saved?.review_api_key_id ?? null)
      const limits = saved?.review_model_limits || {}
      setMaxRequests(limits.max_requests ? String(limits.max_requests) : "")
      setMaxTokens(limits.max_total_tokens ? String(limits.max_total_tokens) : "")
      const rl = saved?.review_rate_limit || {}
      const rlStr = (key: string) => (rl[key] ? String(rl[key]) : "")
      setRequestsPerMinute(rlStr("requests_per_minute"))
      setRequestsPer5h(rlStr("requests_per_5h"))
      setRequestsPerDay(rlStr("requests_per_day"))
      setRequestsPerWeek(rlStr("requests_per_week"))
      setTokensPerMinute(rlStr("tokens_per_minute"))
      setTokensPerDay(rlStr("tokens_per_day"))
      setTokensPerWeek(rlStr("tokens_per_week"))
      setConcurrentRequests(rlStr("concurrent_requests"))
      setMaxIps(rlStr("max_ips"))
      setIpWindowSeconds(rl.ip_window_seconds ? Number(rl.ip_window_seconds) : 3600)
      setExpiresAt(epochToDateInput(saved?.review_expires_at ?? null))
      setLatestOnly(saved ? Boolean(saved.review_latest_only) : false)
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("projectOverview.review.loadFailed"))
    } finally {
      setLoading(false)
    }
  }, [project?.id, t])

  useEffect(() => {
    if (open) void load()
  }, [open, load])

  const list = (value: unknown): string[] =>
    Array.isArray(value) ? value.map((item) => String(item)).filter(Boolean) : []

  const supportedProviders = useMemo(() => {
    const selected = frameworks.find((item) => item.name === framework)
    // Codex Task authentication requires a pre-registered installation id and
    // bootstrap content. Webhook reviews cannot currently source that identity,
    // so hide Codex until the node reports a stable installation id.
    return (selected?.supported_editors || ["claude", "opencode"])
      .filter((item) => item !== "codex")
  }, [framework, frameworks])

  useEffect(() => {
    if (supportedProviders.length === 0) return
    if (!supportedProviders.includes(provider)) setProvider(supportedProviders[0])
  }, [provider, supportedProviders])

  useEffect(() => {
    if (!open || !project?.id || !provider) return
    void listProjectReviewNodes(project.id, framework, provider)
      .then((result) => setReviewNodes(result.nodes || []))
      .catch(() => setReviewNodes([]))
  }, [open, project?.id, framework, provider])

  const toggleAuto = (checked: boolean) => {
    setReviewAuto(checked)
    if (checked) setNodeIds([]) // mutual exclusion: auto clears manual picks
  }

  const toggleNode = (nodeId: string, checked: boolean) => {
    setReviewAuto(false) // selecting a manual node exits auto mode
    setNodeIds((current) => checked
      ? Array.from(new Set([...current, nodeId]))
      : current.filter((value) => value !== nodeId))
  }

  const save = async () => {
    if (!project?.id) return
    if (enabled && !provider) {
      toast.error(t("projectOverview.review.providerRequired"))
      return
    }
    if (enabled && !reviewAuto && nodeIds.length === 0) {
      toast.error(t("projectOverview.review.nodeRequired"))
      return
    }
    if (enabled && apiKeyId == null) {
      toast.error(t("projectOverview.review.parentApiKeyRequired"))
      return
    }
    const limits: Record<string, number> = {}
    if (maxRequests.trim()) limits.max_requests = Math.max(0, Number(maxRequests) || 0)
    if (maxTokens.trim()) limits.max_total_tokens = Math.max(0, Number(maxTokens) || 0)
    // 速率限制：留空/非正数 = 该项不限制，直接不下发该键。
    const rateLimit: Record<string, number> = {}
    const putRate = (key: string, raw: string) => {
      const parsed = Number(raw)
      if (raw.trim() && Number.isFinite(parsed) && parsed > 0) rateLimit[key] = parsed
    }
    putRate("requests_per_minute", requestsPerMinute)
    putRate("requests_per_5h", requestsPer5h)
    putRate("requests_per_day", requestsPerDay)
    putRate("requests_per_week", requestsPerWeek)
    putRate("tokens_per_minute", tokensPerMinute)
    putRate("tokens_per_day", tokensPerDay)
    putRate("tokens_per_week", tokensPerWeek)
    putRate("concurrent_requests", concurrentRequests)
    putRate("max_ips", maxIps)
    if (rateLimit.max_ips) rateLimit.ip_window_seconds = ipWindowSeconds
    try {
      setSaving(true)
      const saved = await saveProjectWebhook(project.id, {
        events: ["push", "pull_request"],
        active: true,
        review_framework: framework,
        review_provider: provider,
        review_node_ids: reviewAuto ? [] : nodeIds,
        review_skill_config: skills,
        review_mcp_config: mcp,
        review_plugin_config: plugins,
        review_auto: reviewAuto,
        review_enabled: enabled,
        review_model_id: modelId || null,
        review_prompt_id: promptId || "",
        review_api_key_id: apiKeyId,
        review_model_limits: limits,
        review_rate_limit: rateLimit,
        review_expires_at: dateInputToEpoch(expiresAt),
        review_latest_only: latestOnly,
      }, exists)
      setConfig(saved)
      toast.success(t("projectOverview.review.saved"))
      onSuccess?.()
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("projectOverview.review.saveFailed"))
    } finally {
      setSaving(false)
    }
  }

  const resyncCallback = async () => {
    if (!project?.id) return
    setResyncing(true)
    try {
      const saved = await resyncProjectWebhookCallback(project.id)
      setConfig(saved)
      toast.success(t("projectOverview.review.callbackUpdated"))
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("projectOverview.review.callbackUpdateFailed"))
    } finally {
      setResyncing(false)
    }
  }

  // Guided first step: create the platform webhook (callback URL) only, with
  // review left disabled. Only after it exists do we reveal the review config.
  const createWebhook = async () => {
    if (!project?.id) return
    setCreatingWebhook(true)
    try {
      const saved = await saveProjectWebhook(project.id, {
        events: ["push", "pull_request"],
        active: true,
        review_enabled: false,
      }, false)
      setConfig(saved)
      toast.success(t("projectOverview.review.webhookCreated"))
      onSuccess?.()
    } catch (error) {
      toast.error(error instanceof Error ? error.message : t("projectOverview.review.saveFailed"))
    } finally {
      setCreatingWebhook(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-3xl">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <IconViewfinder className="size-5" />
            {t("projectOverview.review.title")}
          </DialogTitle>
        </DialogHeader>

        {loading ? (
          <div className="flex h-40 items-center justify-center"><IconLoader className="animate-spin" /></div>
        ) : !exists ? (
          // Guided empty state: no webhook yet. The user must create the
          // callback first; only then is the review configuration revealed.
          <div className="flex flex-col items-center gap-4 py-8 text-center">
            <div className="rounded-full bg-muted p-4">
              <IconViewfinder className="size-8 text-muted-foreground" />
            </div>
            <div className="space-y-1">
              <p className="font-medium">{t("projectOverview.review.setupTitle")}</p>
              <p className="mx-auto max-w-md text-sm text-muted-foreground">
                {t("projectOverview.review.setupHint")}
              </p>
            </div>
            <Button disabled={creatingWebhook} onClick={() => void createWebhook()}>
              {creatingWebhook ? <IconLoader className="animate-spin" /> : <IconRefresh className="size-4" />}
              {t("projectOverview.review.createCallback")}
            </Button>
          </div>
        ) : (
          <Tabs defaultValue="config">
            <TabsList>
              <TabsTrigger value="config">{t("projectOverview.review.tabConfig")}</TabsTrigger>
              <TabsTrigger value="manage">{t("projectOverview.review.tabManage")}</TabsTrigger>
              <TabsTrigger value="deliveries">{t("projectOverview.review.tabDeliveries")}</TabsTrigger>
            </TabsList>

            <TabsContent value="config" className="space-y-5">
              <ConfigPanel
                t={t}
                frameworks={frameworks}
                framework={framework}
                setFramework={setFramework}
                supportedProviders={supportedProviders}
                provider={provider}
                setProvider={setProvider}
                reviewNodes={reviewNodes}
                nodeIds={nodeIds}
                toggleNode={toggleNode}
                reviewAuto={reviewAuto}
                toggleAuto={toggleAuto}
                skills={skills}
                setSkills={setSkills}
                mcp={mcp}
                setMcp={setMcp}
                plugins={plugins}
                setPlugins={setPlugins}
                availableMcp={availableMcp}
                availableSkills={availableSkills}
                availablePlugins={availablePlugins}
                mapSkillItem={mapSkillItem}
                mapPluginItem={mapPluginItem}
                skillItemState={skillItemState}
                pluginItemState={pluginItemState}
                models={models}
                modelId={modelId}
                setModelId={setModelId}
                promptId={promptId}
                setPromptId={setPromptId}
                parentKeys={parentKeys}
                apiKeyId={apiKeyId}
                setApiKeyId={setApiKeyId}
                maxRequests={maxRequests}
                setMaxRequests={setMaxRequests}
                maxTokens={maxTokens}
                setMaxTokens={setMaxTokens}
                requestsPerMinute={requestsPerMinute}
                setRequestsPerMinute={setRequestsPerMinute}
                requestsPer5h={requestsPer5h}
                setRequestsPer5h={setRequestsPer5h}
                requestsPerDay={requestsPerDay}
                setRequestsPerDay={setRequestsPerDay}
                requestsPerWeek={requestsPerWeek}
                setRequestsPerWeek={setRequestsPerWeek}
                tokensPerMinute={tokensPerMinute}
                setTokensPerMinute={setTokensPerMinute}
                tokensPerDay={tokensPerDay}
                setTokensPerDay={setTokensPerDay}
                tokensPerWeek={tokensPerWeek}
                setTokensPerWeek={setTokensPerWeek}
                concurrentRequests={concurrentRequests}
                setConcurrentRequests={setConcurrentRequests}
                maxIps={maxIps}
                setMaxIps={setMaxIps}
                ipWindowSeconds={ipWindowSeconds}
                setIpWindowSeconds={setIpWindowSeconds}
                expiresAt={expiresAt}
                setExpiresAt={setExpiresAt}
                latestOnly={latestOnly}
                setLatestOnly={setLatestOnly}
                enabled={enabled}
                setEnabled={setEnabled}
              />
            </TabsContent>

            <TabsContent value="manage">
              <ManagePanel t={t} config={config} inflight={inflight} onResync={resyncCallback} resyncing={resyncing} />
            </TabsContent>

            <TabsContent value="deliveries">
              <DeliveriesPanel t={t} events={events} />
            </TabsContent>
          </Tabs>
        )}

        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>{t("projectOverview.review.cancel")}</Button>
          {exists && (
            <Button disabled={loading || saving} onClick={() => void save()}>
              {saving && <IconLoader className="animate-spin" />}
              {t("projectOverview.review.save")}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

interface ConfigPanelProps {
  t: (key: string, opts?: Record<string, unknown>) => string
  frameworks: ReviewFrameworkInfo[]
  framework: string
  setFramework: (value: string) => void
  supportedProviders: string[]
  provider: string
  setProvider: (value: string) => void
  reviewNodes: ReviewNodeInfo[]
  nodeIds: string[]
  toggleNode: (nodeId: string, checked: boolean) => void
  reviewAuto: boolean
  toggleAuto: (checked: boolean) => void
  skills: ConfigEntry[]
  setSkills: (value: ConfigEntry[]) => void
  mcp: ConfigEntry[]
  setMcp: (value: ConfigEntry[]) => void
  plugins: ConfigEntry[]
  setPlugins: (value: ConfigEntry[]) => void
  availableMcp: AvailableMcpItem[]
  availableSkills: SkillListingItem[]
  availablePlugins: PluginListingItem[]
  mapSkillItem: (item: ResourceItem) => ConfigEntry
  mapPluginItem: (item: ResourceItem) => ConfigEntry
  skillItemState: (item: ResourceItem) => ItemState
  pluginItemState: (item: ResourceItem) => ItemState
  models: GatewayModelOption[]
  modelId: string
  setModelId: (value: string) => void
  promptId: string
  setPromptId: (value: string) => void
  parentKeys: ParentKeyItem[]
  apiKeyId: number | null
  setApiKeyId: (value: number | null) => void
  maxRequests: string
  setMaxRequests: (value: string) => void
  maxTokens: string
  setMaxTokens: (value: string) => void
  requestsPerMinute: string
  setRequestsPerMinute: (value: string) => void
  requestsPer5h: string
  setRequestsPer5h: (value: string) => void
  requestsPerDay: string
  setRequestsPerDay: (value: string) => void
  requestsPerWeek: string
  setRequestsPerWeek: (value: string) => void
  tokensPerMinute: string
  setTokensPerMinute: (value: string) => void
  tokensPerDay: string
  setTokensPerDay: (value: string) => void
  tokensPerWeek: string
  setTokensPerWeek: (value: string) => void
  concurrentRequests: string
  setConcurrentRequests: (value: string) => void
  maxIps: string
  setMaxIps: (value: string) => void
  ipWindowSeconds: number
  setIpWindowSeconds: (value: number) => void
  expiresAt: string
  setExpiresAt: (value: string) => void
  latestOnly: boolean
  setLatestOnly: (value: boolean) => void
  enabled: boolean
  setEnabled: (value: boolean) => void
}

function ConfigPanel(props: ConfigPanelProps) {
  const { t } = props
  const [limitsOpen, setLimitsOpen] = useState(false)
  const [sessionConfigOpen, setSessionConfigOpen] = useState(false)
  return (
    <>
      {/* Review 框架：仅选择审查方式，不再要求预装环境（review 作为 skill 隔离交付）。 */}
      <section className="space-y-2">
        <div className="flex items-center gap-1">
          <Label>{t("projectOverview.review.framework")}</Label>
          <Hint label={t("projectOverview.review.frameworkHint")} />
        </div>
        <RadioGroup value={props.framework} onValueChange={props.setFramework} className="gap-2">
          {props.frameworks.map((fw) => (
            <label key={fw.name} className="flex cursor-pointer items-start gap-3 rounded-md border p-3">
              <RadioGroupItem value={fw.name} className="mt-1" />
              <div>
                <div className="font-medium">{fw.label}</div>
                <p className="mt-1 text-xs text-muted-foreground">{fw.description}</p>
              </div>
            </label>
          ))}
          {props.frameworks.length === 0 && (
            <p className="text-xs text-muted-foreground">{t("projectOverview.review.frameworkNone")}</p>
          )}
        </RadioGroup>
      </section>

      {/* Provider: the Review Task drives this CLI directly. Rendered as a
          select; Codex stays visible-but-disabled with its reason. */}
      <section className="space-y-2">
        <div className="flex items-center gap-1">
          <Label>{t("projectOverview.review.provider")}</Label>
          <Hint label={t("projectOverview.review.providerHint")} />
        </div>
        <Select value={props.provider} onValueChange={props.setProvider}>
          <SelectTrigger className="w-full">
            <SelectValue placeholder={t("projectOverview.review.providerRequired")} />
          </SelectTrigger>
          <SelectContent>
            {ALL_PROVIDERS.map((item) => {
              const supported = props.supportedProviders.includes(item.value)
              return (
                <SelectItem key={item.value} value={item.value} disabled={!supported}>
                  <span className="flex items-center gap-2">
                    <span>{item.label}</span>
                    {!supported && (
                      <span className="text-xs text-muted-foreground">
                        {item.value === "codex"
                          ? t("projectOverview.review.providerCodexDisabled")
                          : t("projectOverview.review.providerUnsupported")}
                      </span>
                    )}
                  </span>
                </SelectItem>
              )
            })}
          </SelectContent>
        </Select>
      </section>

      {/* Node pool: manual ids or automatic selection from authorized execution nodes. */}
      <section className="space-y-2">
        <div className="flex items-center gap-1">
          <Label>{t("projectOverview.review.nodes")}</Label>
          <Hint label={t("projectOverview.review.nodesHint")} />
        </div>
        <div className="max-h-80 space-y-2 overflow-y-auto rounded-md border p-2">
          <label
            className={`flex cursor-pointer items-start gap-3 rounded-md border p-3 ${props.reviewAuto ? "border-primary" : ""}`}
          >
            <Checkbox
              checked={props.reviewAuto}
              onCheckedChange={(checked) => props.toggleAuto(Boolean(checked))}
            />
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2">
                <span className="font-medium">{t("projectOverview.review.autoNode")}</span>
                <Badge variant="outline">{t("projectOverview.review.autoNode")}</Badge>
              </div>
              <p className="mt-1 text-xs text-muted-foreground">{t("projectOverview.review.autoNodeHint")}</p>
            </div>
          </label>

          {props.reviewNodes.map((node) => {
            const selectable = Boolean(node.review_ready)
            const selected = props.nodeIds.includes(node.node_id)
            return (
              <label
                key={node.node_id}
                className={`flex cursor-pointer items-start gap-3 rounded-md border p-3 ${selected ? "border-primary" : ""} ${selectable ? "" : "opacity-60"}`}
              >
                <Checkbox
                  checked={selected}
                  disabled={!selectable || props.reviewAuto}
                  onCheckedChange={(checked) => props.toggleNode(node.node_id, Boolean(checked))}
                />
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="truncate font-medium">{node.node_name || node.node_id}</span>
                    <span className="text-xs text-muted-foreground">· {node.node_id}</span>
                    <Badge variant={selectable ? "outline" : "secondary"}>
                      {node.review_in_use}/{node.review_capacity}
                    </Badge>
                  </div>
                  {!selectable && (
                    <p className="mt-1 text-xs text-destructive">
                      {node.review_reason || node.review_missing.join(", ")}
                    </p>
                  )}
                </div>
              </label>
            )
          })}

          {props.reviewNodes.length === 0 && (
            <div className="p-4 text-center text-sm text-muted-foreground">{t("projectOverview.review.noNode")}</div>
          )}
        </div>
      </section>

      {/* 父 API Key + Review 模型：可搜索、宽满父容器。 */}
      <section className="grid grid-cols-1 gap-4 sm:grid-cols-2">
        <div className="space-y-2">
          <div className="flex items-center gap-1">
            <Label>{t("projectOverview.review.parentApiKey")}</Label>
            <Hint label={t("projectOverview.review.parentApiKeyHint")} />
          </div>
          <SearchSelect
            value={props.apiKeyId == null ? "" : String(props.apiKeyId)}
            onChange={(v) => props.setApiKeyId(v ? Number(v) : null)}
            options={props.parentKeys.map((key) => ({
              value: String(key.id),
              label: key.name || key.key_masked || `#${key.id}`,
              hint: key.key_masked,
              disabled: key.disabled,
            }))}
            placeholder={t("projectOverview.review.parentApiKeyRequired")}
            emptyHint={t("projectOverview.review.parentApiKeyEmpty")}
          />
        </div>
        <div className="space-y-2">
          <div className="flex items-center gap-1">
            <Label>{t("projectOverview.review.model")}</Label>
            <Hint label={t("projectOverview.review.modelHint")} />
          </div>
          <SearchSelect
            value={props.modelId || "__inherit__"}
            onChange={(v) => props.setModelId(v === "__inherit__" ? "" : v)}
            options={props.models.map((model) => ({ value: model.value, label: model.label, hint: model.value }))}
            placeholder={t("projectOverview.review.modelInherit")}
            emptyHint={t("projectOverview.review.modelEmpty")}
            inheritLabel={t("projectOverview.review.modelInherit")}
          />
        </div>
      </section>

      <Collapsible open={sessionConfigOpen} onOpenChange={setSessionConfigOpen}>
        <div className="rounded-md border">
          <CollapsibleTrigger className="flex w-full items-center justify-between px-3 py-2 text-left text-sm font-medium hover:bg-muted/50">
            <div className="flex items-center gap-1">
              <span>{t("projectOverview.review.advancedSessionConfig")}</span>
              <Hint label={t("projectOverview.review.advancedSessionConfigHint")} />
            </div>
            <span className="text-xs text-muted-foreground">{sessionConfigOpen ? "收起" : "展开"}</span>
          </CollapsibleTrigger>
          <CollapsibleContent>
            <div className="border-t p-3">
              <Tabs defaultValue="prompt" className="w-full">
                <TabsList className="grid w-full grid-cols-4">
                  <TabsTrigger value="prompt">{t("projectOverview.review.tabPrompt")}</TabsTrigger>
                  <TabsTrigger value="skill">Skill ({props.skills.length})</TabsTrigger>
                  <TabsTrigger value="mcp">MCP ({props.mcp.length})</TabsTrigger>
                  <TabsTrigger value="plugin">Plugin ({props.plugins.length})</TabsTrigger>
                </TabsList>
                <TabsContent value="prompt" className="mt-3 space-y-2">
                  <ProjectPromptSelector
                    value={props.promptId}
                    onChange={props.setPromptId}
                    provider={props.provider}
                  />
                  <p className="text-[11px] text-muted-foreground">
                    {t("projectOverview.review.promptHint")}
                  </p>
                </TabsContent>
                <TabsContent value="skill" className="mt-3">
                  <EditorResourcePicker
                    label="Skills"
                    items={props.availableSkills}
                    selected={props.skills}
                    onChange={props.setSkills}
                    mapItem={props.mapSkillItem}
                    itemState={props.skillItemState}
                  />
                </TabsContent>
                <TabsContent value="mcp" className="mt-3">
                  <EditorResourcePicker
                    label="MCP 服务"
                    items={props.availableMcp}
                    selected={props.mcp}
                    onChange={props.setMcp}
                  />
                </TabsContent>
                <TabsContent value="plugin" className="mt-3">
                  <EditorResourcePicker
                    label="Plugins"
                    items={props.availablePlugins}
                    selected={props.plugins}
                    onChange={props.setPlugins}
                    mapItem={props.mapPluginItem}
                    itemState={props.pluginItemState}
                  />
                </TabsContent>
              </Tabs>
            </div>
          </CollapsibleContent>
        </div>
      </Collapsible>

      {/* 每次限额：折叠面板，文案强调"每次单独 Review"而非合计 */}
      <Collapsible open={limitsOpen} onOpenChange={setLimitsOpen}>
        <div className="rounded-md border">
          <CollapsibleTrigger className="flex w-full items-center justify-between px-3 py-2 text-left text-sm font-medium hover:bg-muted/50">
            <div className="flex items-center gap-1">
              <span>{t("projectOverview.review.advancedLimits")}</span>
              <Hint label={t("projectOverview.review.advancedLimitsHint")} />
            </div>
            <span className="text-xs text-muted-foreground">{limitsOpen ? "收起" : "展开"}</span>
          </CollapsibleTrigger>
          <CollapsibleContent>
            <div className="space-y-4 border-t px-3 py-3">
              {/* 累计配额：整段 Review 生命周期内的历史总量上限。 */}
              <div>
                <p className="mb-2 text-xs font-medium text-muted-foreground">
                  {t("projectOverview.review.limitsQuotaTitle")}
                </p>
                <div className="grid gap-3 sm:grid-cols-2">
                  <NumberField label={t("projectOverview.review.maxRequests")} value={props.maxRequests}
                    onChange={props.setMaxRequests} hint={t("projectOverview.review.maxRequestsHint")}
                    placeholder={t("projectOverview.review.limitUnlimited")} />
                  <NumberField label={t("projectOverview.review.maxTokens")} value={props.maxTokens}
                    onChange={props.setMaxTokens} hint={t("projectOverview.review.maxTokensHint")}
                    placeholder={t("projectOverview.review.limitUnlimited")} />
                </div>
              </div>
              {/* 速率限制：窗口内节流，按单次 Review 的子 Key 独立计数。 */}
              <div>
                <p className="mb-2 text-xs font-medium text-muted-foreground">
                  {t("projectOverview.review.limitsRateTitle")}
                </p>
                <div className="grid gap-3 sm:grid-cols-2">
                  <NumberField label={t("projectOverview.review.rpm")} value={props.requestsPerMinute}
                    onChange={props.setRequestsPerMinute} placeholder={t("projectOverview.review.limitUnlimited")} />
                  <NumberField label={t("projectOverview.review.tpm")} value={props.tokensPerMinute}
                    onChange={props.setTokensPerMinute} placeholder={t("projectOverview.review.limitUnlimited")} />
                  <NumberField label={t("projectOverview.review.rp5h")} value={props.requestsPer5h}
                    onChange={props.setRequestsPer5h} placeholder={t("projectOverview.review.limitUnlimited")} />
                  <NumberField label={t("projectOverview.review.tpd")} value={props.tokensPerDay}
                    onChange={props.setTokensPerDay} placeholder={t("projectOverview.review.limitUnlimited")} />
                  <NumberField label={t("projectOverview.review.rpd")} value={props.requestsPerDay}
                    onChange={props.setRequestsPerDay} placeholder={t("projectOverview.review.limitUnlimited")} />
                  <NumberField label={t("projectOverview.review.tpw")} value={props.tokensPerWeek}
                    onChange={props.setTokensPerWeek} placeholder={t("projectOverview.review.limitUnlimited")} />
                  <NumberField label={t("projectOverview.review.rpw")} value={props.requestsPerWeek}
                    onChange={props.setRequestsPerWeek} placeholder={t("projectOverview.review.limitUnlimited")} />
                  <NumberField label={t("projectOverview.review.concurrent")} value={props.concurrentRequests}
                    onChange={props.setConcurrentRequests} placeholder={t("projectOverview.review.limitUnlimited")} />
                  <NumberField label={t("projectOverview.review.maxIps")} value={props.maxIps}
                    onChange={props.setMaxIps} placeholder={t("projectOverview.review.limitUnlimited")} />
                  <div className="grid gap-1.5">
                    <Label className="text-xs">{t("projectOverview.review.ipWindow")}</Label>
                    <Select
                      value={String(props.ipWindowSeconds || 3600)}
                      disabled={!props.maxIps.trim()}
                      onValueChange={(v) => props.setIpWindowSeconds(Number(v))}
                    >
                      <SelectTrigger className="w-full"><SelectValue /></SelectTrigger>
                      <SelectContent>
                        <SelectItem value="3600">1 小时</SelectItem>
                        <SelectItem value="21600">6 小时</SelectItem>
                        <SelectItem value="86400">1 天</SelectItem>
                        <SelectItem value="604800">7 天</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>
                </div>
              </div>
              {/* 子 Key 有效期。 */}
              <div className="grid gap-1.5">
                <Label className="text-xs">{t("projectOverview.review.expiresAt")}</Label>
                <Input type="date" value={props.expiresAt}
                  onChange={(e) => props.setExpiresAt(e.target.value)} />
                <p className="text-[11px] text-muted-foreground">{t("projectOverview.review.expiresAtHint")}</p>
              </div>
            </div>
          </CollapsibleContent>
        </div>
      </Collapsible>

      <section className="flex items-center justify-between rounded-md border p-3">
        <div className="flex items-center gap-1">
          <Label>{t("projectOverview.review.latestOnly")}</Label>
          <Hint label={t("projectOverview.review.latestOnlyHint")} />
        </div>
        <Switch checked={props.latestOnly} onCheckedChange={props.setLatestOnly} />
      </section>

      <section className="flex items-center justify-between rounded-md border p-3">
        <div className="flex items-center gap-1">
          <Label>{t("projectOverview.review.autoReview")}</Label>
          <Hint label={t("projectOverview.review.autoReviewHint")} />
        </div>
        <Switch checked={props.enabled} onCheckedChange={props.setEnabled} />
      </section>
    </>
  )
}

interface ManagePanelProps {
  t: (key: string, opts?: Record<string, unknown>) => string
  config: ProjectWebhookConfig | null
  inflight: number
  onResync: () => void
  resyncing: boolean
}

function ManagePanel({ t, config, inflight, onResync, resyncing }: ManagePanelProps) {
  if (!config) {
    return <div className="p-6 text-center text-sm text-muted-foreground">{t("projectOverview.review.notConfigured")}</div>
  }
  return (
    <div className="space-y-4">
      <section className="space-y-3 rounded-md border p-3 text-sm">
        <div className="flex items-center justify-between gap-2">
          <span className="text-muted-foreground">{t("projectOverview.review.callbackUrl")}</span>
          <Button variant="outline" size="sm" onClick={onResync} disabled={resyncing} className="shrink-0">
            {resyncing ? <IconLoader className="animate-spin" /> : <IconRefresh className="size-4" />}
            <span className="truncate">{t("projectOverview.review.updateCallback")}</span>
          </Button>
        </div>
        <p className="break-all font-mono text-xs">{config.callback_url}</p>
        <div className="flex justify-between"><span className="text-muted-foreground">{t("projectOverview.review.secret")}</span>
          <span className="font-mono text-xs">{config.secret_masked || "—"}</span></div>
        <div className="flex justify-between"><span className="text-muted-foreground">{t("projectOverview.review.platform")}</span>
          <span>{config.platform}</span></div>
        <div className="flex justify-between"><span className="text-muted-foreground">{t("projectOverview.review.inflight")}</span>
          <span>{inflight}</span></div>
        {config.last_error && (
          <div className="flex justify-between gap-2"><span className="text-muted-foreground">{t("projectOverview.review.lastError")}</span>
            <span className="max-w-[60%] truncate text-destructive">{config.last_error}</span></div>
        )}
      </section>
    </div>
  )
}

interface DeliveriesPanelProps {
  t: (key: string, opts?: Record<string, unknown>) => string
  events: ReviewEventSummary[]
}

function DeliveriesPanel({ t, events }: DeliveriesPanelProps) {
  return (
    <section className="space-y-2">
      <Label>{t("projectOverview.review.recentDeliveries")}</Label>
      <div className="max-h-[60vh] space-y-2 overflow-y-auto rounded-md border p-2">
        {events.map((event) => (
          <div key={event.id} className="rounded-md border p-2 text-sm">
            <div className="flex items-center justify-between">
              <span className="font-medium">
                {event.event_type === "pull_request"
                  ? `PR #${event.pr_number || "?"}`
                  : `${t("projectOverview.review.push")} ${(event.commit_sha || "").slice(0, 8)}`}
              </span>
              <Badge variant="outline">{event.status}</Badge>
            </div>
            <div className="mt-1 flex flex-wrap gap-3 text-xs text-muted-foreground">
              <span>{t("projectOverview.review.findings", { count: event.finding_count })}</span>
              {event.attempts > 0 && <span>{t("projectOverview.review.attempts", { count: event.attempts })}</span>}
              {event.last_error && <span className="text-destructive">{event.last_error}</span>}
            </div>
          </div>
        ))}
        {events.length === 0 && (
          <div className="p-4 text-center text-sm text-muted-foreground">{t("projectOverview.review.noDeliveries")}</div>
        )}
      </div>
    </section>
  )
}
