/** 内网穿透方案池 —— 配置 frpc / cloudflared / npc 代理服务器的连接信息。
 *
 * 一个方案 = 一套可复用的代理服务器配置(连接信息 + 端口段/域名),绑定(暴露端口)
 * 时选用。后端:monkeycode_compat/routes_tunnel.py。客户端:src/api/tunnelClient.ts。
 *
 * 安全提醒:绑定后的公网地址即凭证,泄漏等同开放访问,使用者自负。
 */
import { useEffect, useMemo, useRef, useState } from "react"
import { Plus, Trash2, Pencil, AlertTriangle, ExternalLink, CircleQuestionMark, ChevronRight, ChevronDown, Play, Square } from "lucide-react"
import {
  AdminPage,
  SectionCard,
  SimpleTable,
} from "@/components/manager/platform-page"
import type { SimpleTableColumn } from "@/components/manager/platform-page"
import { ManagerRefreshButton } from "@/components/manager/manager-header-actions"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog"
import { Spinner } from "@/components/ui/spinner"
import { toast } from "sonner"
import {
  createTunnelScheme,
  createTunnel,
  deleteTunnelScheme,
  deleteTunnel,
  listTunnelSchemes,
  listSchemeBindings,
  startTunnel,
  stopTunnel,
  updateTunnel,
  updateTunnelScheme,
} from "@/api/tunnelClient"
import type { TunnelBinding, TunnelKind, TunnelScheme, TunnelSchemeConfig } from "@/api/tunnelClient"
import { listNodes } from "@/@admin-port/api/nodes"
import type { NodeInfo as AdminNodeInfo } from "@/@admin-port/api/nodes"

interface SchemeFormValues {
  name: string
  kind: TunnelKind
  // frpc / npc
  server_addr: string
  server_port: string
  token: string
  port_range_lo: string
  port_range_hi: string
  /** frpc/npc:可选对外访问域名。cloudflared managed:必填根域名。 */
  domain: string
  // cloudflared
  cf_mode: "quick" | "managed"
  cf_api_token: string
  cf_account_id: string
  cf_zone_id: string
  enabled: boolean
}

const EMPTY_FORM: SchemeFormValues = {
  name: "",
  kind: "frpc",
  server_addr: "",
  server_port: "",
  token: "",
  port_range_lo: "",
  port_range_hi: "",
  domain: "",
  cf_mode: "quick",
  cf_api_token: "",
  cf_account_id: "",
  cf_zone_id: "",
  enabled: true,
}

const CF_MODE_HELP: Record<"quick" | "managed", string> = {
  quick:
    "免登录。节点启动 cloudflared 后由 Cloudflare 随机分配一个 *.trycloudflare.com 域名,无需账号和域名,适合临时调试。地址每次重启都会变。",
  managed:
    "使用你自己的 Cloudflare 账号和域名。方案里存一次账号凭证 + 根域名,之后每条绑定只填子域名,平台自动创建 Tunnel、配置 ingress、建 DNS 记录,删除绑定时自动回收。",
}

/** 必填标记。 */
function Req() {
  return <span className="ml-0.5 text-destructive">*</span>
}

function formFromConfig(s: TunnelScheme): SchemeFormValues {
  const c = s.config || {}
  const rng = Array.isArray(c.port_range) ? (c.port_range as number[]) : []
  return {
    name: s.name,
    kind: s.kind,
    server_addr: String(c.server_addr || ""),
    server_port: String(c.server_port || ""),
    token: String(c.token || ""),
    port_range_lo: rng[0] != null ? String(rng[0]) : "",
    port_range_hi: rng[1] != null ? String(rng[1]) : "",
    domain: String(c.domain || ""),
    cf_mode: (c.mode as "quick" | "managed") || "quick",
    cf_api_token: String(c.api_token || ""),
    cf_account_id: String(c.account_id || ""),
    cf_zone_id: String(c.zone_id || ""),
    enabled: s.enabled,
  }
}

function configFromForm(v: SchemeFormValues): TunnelSchemeConfig {
  if (v.kind === "frpc" || v.kind === "npc") {
    return {
      server_addr: v.server_addr.trim(),
      server_port: Number(v.server_port) || 0,
      token: v.token.trim(),
      port_range: [Number(v.port_range_lo) || 0, Number(v.port_range_hi) || 0],
      domain: v.domain.trim(),
    }
  }
  // cloudflared
  if (v.cf_mode === "quick") {
    return { mode: "quick" }
  }
  return {
    mode: "managed",
    api_token: v.cf_api_token.trim(),
    account_id: v.cf_account_id.trim(),
    zone_id: v.cf_zone_id.trim(),
    domain: v.domain.trim(),
  }
}

function summarizeConfig(s: TunnelScheme): string {
  const c = s.config || {}
  const domain = String(c.domain || "")
  if (s.kind === "cloudflared") {
    if (c.mode === "managed") {
      return domain ? `managed · *.${domain}` : "managed · 未配根域名(需补)"
    }
    return "quick · trycloudflare(免登录随机域名)"
  }
  const rng = Array.isArray(c.port_range) ? (c.port_range as number[]) : []
  const host = domain || String(c.server_addr || "")
  const via = domain ? ` (连 ${c.server_addr || ""})` : ""
  return `${host}:${c.server_port || ""}${via} · 端口段 ${rng[0] ?? "?"}-${rng[1] ?? "?"}`
}

function targetLabel(binding: TunnelBinding, nodes: AdminNodeInfo[]): string {
  if (binding.node_id === "__main__") return "主服务"
  const node = nodes.find((item) => item.node_id === binding.node_id)
  return node?.node_name || binding.node_id
}

function formatBindingTime(timestamp?: number): string {
  if (!timestamp) return "未知"
  return new Date(timestamp * 1000).toLocaleString("zh-CN", { hour12: false })
}

const BINDING_STATUS: Record<string, string> = {
  running: "运行中",
  pending: "启动中",
  failed: "失败",
  stopped: "已停止",
}

interface SchemeRow extends Record<string, unknown> {
  id: string
  name: string
  kind: TunnelKind
  summary: string
  enabled: boolean
  raw: TunnelScheme
}

export function TunnelSchemes() {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [schemes, setSchemes] = useState<TunnelScheme[]>([])
  const [deleteLoadingId, setDeleteLoadingId] = useState<string | null>(null)

  const [modalOpen, setModalOpen] = useState(false)
  const [editing, setEditing] = useState<TunnelScheme | null>(null)
  const [saving, setSaving] = useState(false)
  const [modalError, setModalError] = useState<string | null>(null)
  const [form, setForm] = useState<SchemeFormValues>(EMPTY_FORM)
  const [confirmRow, setConfirmRow] = useState<SchemeRow | null>(null)
  const [nodes, setNodes] = useState<AdminNodeInfo[]>([])
  const [expandedSchemeIds, setExpandedSchemeIds] = useState<Set<string>>(new Set())
  const [schemeBindings, setSchemeBindings] = useState<Record<string, TunnelBinding[]>>({})
  const [bindingLoading, setBindingLoading] = useState<Record<string, boolean>>({})
  const [proxyOpen, setProxyOpen] = useState(false)
  const [proxyEditing, setProxyEditing] = useState<TunnelBinding | null>(null)
  const [proxySaving, setProxySaving] = useState(false)
  const [proxyError, setProxyError] = useState<string | null>(null)
  const [proxySchemeId, setProxySchemeId] = useState("")
  const [proxyForm, setProxyForm] = useState({
    node_id: "__main__",
    local_host: "127.0.0.1",
    local_port: "",
    subdomain: "",
  })

  const isEdit = !!editing
  const proxyScheme = schemes.find((s) => s.id === proxySchemeId)
  const proxyNeedsSubdomain = proxyScheme?.kind === "cloudflared" && proxyScheme.config?.mode === "managed"
  const proxyDomain = String(proxyScheme?.config?.domain || "")

  // 异步收敛轮询的定时器句柄:绑定创建/启停/删除后,运行时服务需要几秒才能把
  // client_status 从 pending 翻成 running/failed。只在有 pending 绑定时启动短周期
  // 轮询,全部稳定后停止,避免后台常驻请求。
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null)
  const hasPendingBinding = Object.values(schemeBindings).some(
    (items) => items && items.some((b) => b.client_status === "pending"),
  )

  const loadNodes = async () => {
    try {
      setNodes(await listNodes())
    } catch {
      // The main-service option still works when the admin node list is unavailable.
      setNodes([])
    }
  }

  const fetchData = async () => {
    setLoading(true)
    setError(null)
    try {
      setSchemes(await listTunnelSchemes())
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载方案失败")
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void fetchData()
    void loadNodes()
    return () => {
      if (pollRef.current) {
        clearInterval(pollRef.current)
        pollRef.current = null
      }
    }
  }, [])

  const loadSchemeBindings = async (schemeId: string) => {
    setBindingLoading((prev) => ({ ...prev, [schemeId]: true }))
    try {
      const items = await listSchemeBindings(schemeId)
      setSchemeBindings((prev) => ({ ...prev, [schemeId]: items }))
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "加载代理失败")
    } finally {
      setBindingLoading((prev) => ({ ...prev, [schemeId]: false }))
    }
  }

  const toggleExpanded = (schemeId: string) => {
    setExpandedSchemeIds((prev) => {
      const next = new Set(prev)
      if (next.has(schemeId)) next.delete(schemeId)
      else next.add(schemeId)
      return next
    })
    if (!schemeBindings[schemeId]) void loadSchemeBindings(schemeId)
  }

  // 轮询增删:有 pending 绑定时启动,全部稳定后停止。
  useEffect(() => {
    if (hasPendingBinding && !pollRef.current) {
      pollRef.current = setInterval(() => {
        const expanded = Array.from(expandedSchemeIds)
        void Promise.all(expanded.map((id) => loadSchemeBindings(id)))
      }, 3000)
    } else if (!hasPendingBinding && pollRef.current) {
      clearInterval(pollRef.current)
      pollRef.current = null
    }
  }, [hasPendingBinding, expandedSchemeIds])

  const openAddProxy = (schemeId?: string) => {
    const initial = schemeId || schemes.find((s) => s.enabled)?.id || ""
    setProxyEditing(null)
    setProxySchemeId(initial)
    setProxyForm({ node_id: "__main__", local_host: "127.0.0.1", local_port: "", subdomain: "" })
    setProxyError(null)
    setProxyOpen(true)
  }

  const openEditProxy = (binding: TunnelBinding) => {
    const scheme = schemes.find((s) => s.id === binding.scheme_id)
    const domain = String(scheme?.config?.domain || "").trim()
    let subdomain = ""
    if (binding.hostname && domain && binding.hostname.endsWith(`.${domain}`)) {
      subdomain = binding.hostname.slice(0, -(domain.length + 1))
    }
    setProxyEditing(binding)
    setProxySchemeId(binding.scheme_id)
    setProxyForm({
      node_id: binding.node_id,
      local_host: binding.local_host,
      local_port: String(binding.local_port),
      subdomain,
    })
    setProxyError(null)
    setProxyOpen(true)
  }

  const submitProxy = async () => {
    const port = Number(proxyForm.local_port)
    if (!proxySchemeId) { setProxyError("请选择穿透方案"); return }
    if (!proxyForm.node_id) { setProxyError("请选择节点位置"); return }
    if (!port || port < 1 || port > 65535) { setProxyError("端口需为 1-65535"); return }
    if (proxyNeedsSubdomain && !proxyDomain) { setProxyError("方案未配置根域名,请先编辑方案"); return }
    if (proxyNeedsSubdomain && !proxyForm.subdomain.trim()) { setProxyError("请填写子域名"); return }
    const input = {
      scheme_id: proxySchemeId,
      node_id: proxyForm.node_id,
      local_host: proxyForm.local_host.trim() || "127.0.0.1",
      local_port: port,
      ...(proxyNeedsSubdomain ? { subdomain: proxyForm.subdomain.trim() } : {}),
    }
    setProxySaving(true); setProxyError(null)
    try {
      if (proxyEditing) {
        await updateTunnel(proxyEditing.id, input)
        toast.success("已提交修改,运行时服务处理中")
      } else {
        await createTunnel(input)
        toast.success("代理已添加")
      }
      setProxyOpen(false)
      setExpandedSchemeIds((prev) => new Set(prev).add(proxySchemeId))
      await loadSchemeBindings(proxySchemeId)
    } catch (err) {
      setProxyError(err instanceof Error ? err.message : (proxyEditing ? "修改代理失败" : "添加代理失败"))
    } finally {
      setProxySaving(false)
    }
  }

  const changeBindingState = async (binding: TunnelBinding, action: "start" | "stop") => {
    try {
      await (action === "start" ? startTunnel(binding.id) : stopTunnel(binding.id))
      toast.success(action === "start" ? "已请求启动,运行时服务处理中" : "已请求停止,运行时服务处理中")
      await loadSchemeBindings(binding.scheme_id)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : `${action === "start" ? "启动" : "停止"}失败`)
    }
  }

  const removeBinding = async (binding: TunnelBinding) => {
    try {
      await deleteTunnel(binding.id)
      toast.success("已提交删除,资源回收中")
      await loadSchemeBindings(binding.scheme_id)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "删除代理失败")
    }
  }

  const openAdd = () => {
    setEditing(null)
    setModalError(null)
    setForm(EMPTY_FORM)
    setModalOpen(true)
  }

  const openEdit = (s: TunnelScheme) => {
    setEditing(s)
    setModalError(null)
    setForm(formFromConfig(s))
    setModalOpen(true)
  }

  const submit = async () => {
    if (!form.name.trim()) {
      setModalError("请填写方案名称")
      return
    }
    if (form.kind === "cloudflared" && form.cf_mode === "managed") {
      if (!form.cf_api_token.trim() || !form.cf_account_id.trim() || !form.cf_zone_id.trim()) {
        setModalError("managed 模式需要填写 API Token、Account ID、Zone ID 和根域名")
        return
      }
      if (!form.domain.trim()) {
        setModalError("managed 模式需要填写根域名(如 example.com),绑定只填子域名")
        return
      }
    }
    const config = configFromForm(form)
    setSaving(true)
    setModalError(null)
    try {
      if (editing) {
        await updateTunnelScheme(editing.id, { name: form.name.trim(), config, enabled: form.enabled })
        toast.success("方案已更新")
      } else {
        await createTunnelScheme({ name: form.name.trim(), kind: form.kind, config, enabled: form.enabled })
        toast.success("方案已创建")
      }
      setModalOpen(false)
      await fetchData()
    } catch (err) {
      setModalError(err instanceof Error ? err.message : "保存失败")
    } finally {
      setSaving(false)
    }
  }

  const confirmDelete = async () => {
    if (!confirmRow) return
    setDeleteLoadingId(confirmRow.id)
    try {
      await deleteTunnelScheme(confirmRow.id)
      toast.success("方案已删除")
      setConfirmRow(null)
      await fetchData()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "删除失败")
    } finally {
      setDeleteLoadingId(null)
    }
  }

  const rows: SchemeRow[] = useMemo(
    () =>
      schemes.map((s) => ({
        id: s.id,
        name: s.name,
        kind: s.kind,
        summary: summarizeConfig(s),
        enabled: s.enabled,
        raw: s,
      })),
    [schemes],
  )

  const columns: SimpleTableColumn<SchemeRow>[] = [
    {
      key: "expand",
      label: "",
      width: 40,
      render: (_v, r) => (
        <Button
          variant="ghost"
          size="icon"
          onClick={() => toggleExpanded(r.id)}
          title={expandedSchemeIds.has(r.id) ? "收起代理" : "展开代理"}
        >
          {expandedSchemeIds.has(r.id) ? (
            <ChevronDown className="h-4 w-4" />
          ) : (
            <ChevronRight className="h-4 w-4" />
          )}
        </Button>
      ),
    },
    { key: "name", label: "名称", render: (_v, r) => <span className="font-medium">{r.name}</span> },
    {
      key: "kind",
      label: "类型",
      render: (_v, r) => <Badge variant="secondary">{r.kind}</Badge>,
    },
    { key: "summary", label: "配置摘要", render: (_v, r) => <span className="text-xs text-muted-foreground">{r.summary}</span> },
    {
      key: "enabled",
      label: "状态",
      render: (_v, r) => (
        <Badge variant={r.enabled ? "default" : "outline"}>{r.enabled ? "启用" : "停用"}</Badge>
      ),
    },
    {
      key: "actions",
      label: "",
      render: (_v, r) => (
        <div className="flex justify-end gap-1">
          <Button variant="ghost" size="icon" onClick={() => openAddProxy(r.id)} title="添加代理">
            <Plus className="h-4 w-4" />
          </Button>
          <Button variant="ghost" size="icon" onClick={() => openEdit(r.raw)} title="编辑">
            <Pencil className="h-4 w-4" />
          </Button>
          <Button
            variant="ghost"
            size="icon"
            onClick={() => setConfirmRow(r)}
            title="删除"
            disabled={!!deleteLoadingId}
          >
            <Trash2 className="h-4 w-4" />
          </Button>
        </div>
      ),
    },
  ]

  /** 二级表格:该方案下的所有代理(节点/主服务 + 端口 + 域名 + 状态 + 启停)。 */
  const renderProxies = (row: SchemeRow) => {
    const items = schemeBindings[row.id]
    if (bindingLoading[row.id] && !items) {
      return (
        <div className="flex items-center justify-center py-4">
          <Spinner className="h-4 w-4" />
        </div>
      )
    }
    if (!items || items.length === 0) {
      return (
        <div className="flex items-center justify-between gap-3 px-4 py-3">
          <span className="text-xs text-muted-foreground">该方案还没有代理。</span>
          <Button size="sm" variant="outline" onClick={() => openAddProxy(row.id)}>
            <Plus className="mr-1 h-3.5 w-3.5" /> 添加代理
          </Button>
        </div>
      )
    }
    return (
      <div className="divide-y">
        {items.map((b) => {
          const running = b.client_status === "running" || b.client_status === "pending"
          return (
            <div key={b.id} className="flex items-center justify-between gap-3 px-4 py-2">
              <div className="min-w-0 space-y-0.5">
                <div className="flex items-center gap-2 text-sm">
                  <Badge variant="outline">{targetLabel(b, nodes)}</Badge>
                  <span className="font-medium">{b.local_host}:{b.local_port}</span>
                  {b.project_id ? (
                    <span className="text-xs text-muted-foreground">· 项目</span>
                  ) : null}
                </div>
                <div className="truncate text-xs text-muted-foreground">
                  {b.public_addr ? (
                    <a
                      href={b.public_addr.startsWith("http") ? b.public_addr : `http://${b.public_addr}`}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-1 text-blue-600 hover:underline dark:text-blue-400"
                    >
                      {b.public_addr} <ExternalLink className="h-3 w-3" />
                    </a>
                  ) : (
                    "地址生成中…"
                  )}
                </div>
              </div>
              <div className="flex items-center gap-1">
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Badge
                      variant={b.client_status === "failed" ? "destructive" : "outline"}
                      className="cursor-help"
                    >
                      {BINDING_STATUS[b.client_status] || b.client_status}
                    </Badge>
                  </TooltipTrigger>
                  <TooltipContent side="left" className="max-w-[420px] space-y-1">
                    <p>最近更新：{formatBindingTime(b.updated_at)}</p>
                    {b.error ? (
                      <p className="break-words text-destructive">错误：{b.error}</p>
                    ) : (
                      <p>当前没有错误信息</p>
                    )}
                  </TooltipContent>
                </Tooltip>
                <Button
                  variant="ghost"
                  size="icon"
                  title="编辑代理"
                  onClick={() => openEditProxy(b)}
                >
                  <Pencil className="h-4 w-4" />
                </Button>
                <Button
                  variant="ghost"
                  size="icon"
                  title={running ? "停止" : "启动"}
                  onClick={() => void changeBindingState(b, running ? "stop" : "start")}
                >
                  {running ? <Square className="h-4 w-4" /> : <Play className="h-4 w-4" />}
                </Button>
                <Button variant="ghost" size="icon" title="删除代理" onClick={() => void removeBinding(b)}>
                  <Trash2 className="h-4 w-4" />
                </Button>
              </div>
            </div>
          )
        })}
      </div>
    )
  }

  return (
    <AdminPage
      // contentStyle 触发「填充布局」:内容区撑满视口高度,方案卡片吃掉剩余空间,
      // 安全提醒固定在最底部。
      contentStyle={{ gap: 16 }}
      actions={<ManagerRefreshButton onClick={() => void fetchData()} loading={loading} />}
      primaryActions={
        <div className="flex gap-2">
          <Button variant="outline" onClick={() => openAddProxy()} disabled={!schemes.some((s) => s.enabled)}>
            <Plus className="mr-2 h-4 w-4" /> 添加代理
          </Button>
          <Button onClick={openAdd}>
            <Plus className="mr-2 h-4 w-4" /> 新建方案
          </Button>
        </div>
      }
    >
      <SectionCard
        title="内网穿透方案池"
        description="配置 frpc / cloudflared / npc 代理服务器的连接信息,绑定端口时选用。"
        className="flex min-h-0 flex-1 flex-col"
        bodyStyle={{ flex: 1, minHeight: 0, overflowY: "auto" }}
      >
        {loading ? (
          <div className="flex items-center justify-center py-10">
            <Spinner />
          </div>
        ) : error ? (
          <div className="text-sm text-destructive py-6 text-center">{error}</div>
        ) : rows.length === 0 ? (
          <div className="text-sm text-muted-foreground py-10 text-center">还没有方案,点「新建方案」添加一个。</div>
        ) : (
          <SimpleTable
            columns={columns}
            rows={rows}
            expandedRowKeys={expandedSchemeIds}
            renderExpandedRow={(row) => renderProxies(row)}
          />
        )}
      </SectionCard>

      <div className="flex flex-shrink-0 gap-2 rounded-md border border-amber-500/40 bg-amber-500/5 p-3 text-xs text-amber-700 dark:text-amber-400">
        <AlertTriangle className="h-4 w-4 flex-shrink-0 mt-0.5" />
        <div>
          <strong>安全提醒:</strong> 内网穿透会把节点内网服务直接对外暴露。每条绑定生成的公网地址即访问凭证,泄漏等同开放访问。请只暴露非敏感服务(dev server 等),数据库/SSH 等敏感端口谨慎暴露,风险自担。
        </div>
      </div>

      <Dialog open={modalOpen} onOpenChange={setModalOpen}>
        <DialogContent className="grid-rows-[auto_1fr_auto] h-[720px] max-h-[90vh] w-[800px] max-w-[calc(100%-2rem)] sm:max-w-none">
          <DialogHeader>
            <DialogTitle>{isEdit ? "编辑方案" : "新建方案"}</DialogTitle>
          </DialogHeader>
          <div className="min-h-0 space-y-3 overflow-y-auto py-2 pr-1">
            <div className="grid grid-cols-[minmax(0,1fr)_140px] gap-3">
              <div className="space-y-1">
                <Label>名称<Req /></Label>
                <Input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} placeholder="如:公司内网 frps" />
              </div>
              <div className="space-y-1">
                <Label htmlFor="tunnel-enabled">状态</Label>
                <div className="flex h-9 items-center gap-2">
                  <Switch
                    id="tunnel-enabled"
                    checked={form.enabled}
                    onCheckedChange={(c) => setForm({ ...form, enabled: c })}
                  />
                  <Label htmlFor="tunnel-enabled" className="text-sm font-normal cursor-pointer">
                    {form.enabled ? "启用" : "停用"}
                  </Label>
                </div>
              </div>
            </div>
            <div className="space-y-1">
              <Label>类型</Label>
              <div className="flex gap-2">
                {(["frpc", "cloudflared", "npc"] as TunnelKind[]).map((k) => (
                  <Button
                    key={k}
                    variant={form.kind === k ? "default" : "outline"}
                    size="sm"
                    onClick={() => setForm({ ...form, kind: k })}
                    disabled={isEdit}
                  >
                    {k}
                  </Button>
                ))}
              </div>
            </div>

            {(form.kind === "frpc" || form.kind === "npc") && (
              <>
                <div className="space-y-1">
                  <Label>服务器地址 (frps / nps 连接地址)</Label>
                  <Input value={form.server_addr} onChange={(e) => setForm({ ...form, server_addr: e.target.value })} placeholder="frps.example.com 或服务器 IP" />
                </div>
                <div className="space-y-1">
                  <Label>对外访问域名 (可选)</Label>
                  <Input value={form.domain} onChange={(e) => setForm({ ...form, domain: e.target.value })} placeholder="tunnel.example.com" />
                  <p className="text-xs text-muted-foreground">
                    留空则显示「服务器地址:分配端口」;填写后显示「域名:分配端口」。需自行将该域名通过 A/CNAME 解析到 frps/nps 服务器,平台不会自动配置 DNS。
                  </p>
                </div>
                <div className="grid grid-cols-2 gap-3">
                  <div className="space-y-1">
                    <Label>服务器端口</Label>
                    <Input value={form.server_port} onChange={(e) => setForm({ ...form, server_port: e.target.value })} placeholder="7000" />
                  </div>
                  <div className="space-y-1">
                    <Label>Token (可空)</Label>
                    <Input value={form.token} onChange={(e) => setForm({ ...form, token: e.target.value })} placeholder="鉴权 token" />
                  </div>
                </div>
                <div className="grid grid-cols-2 gap-3">
                  <div className="space-y-1">
                    <Label>端口段起</Label>
                    <Input value={form.port_range_lo} onChange={(e) => setForm({ ...form, port_range_lo: e.target.value })} placeholder="30000" />
                  </div>
                  <div className="space-y-1">
                    <Label>端口段止</Label>
                    <Input value={form.port_range_hi} onChange={(e) => setForm({ ...form, port_range_hi: e.target.value })} placeholder="30100" />
                  </div>
                </div>
              </>
            )}

            {form.kind === "cloudflared" && (
              <>
                <div className="space-y-1">
                  <Label>模式<Req /></Label>
                  <Select value={form.cf_mode} onValueChange={(value) => setForm({ ...form, cf_mode: value as "quick" | "managed" })}>
                    <SelectTrigger className="w-full">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="quick">quick</SelectItem>
                      <SelectItem value="managed">managed</SelectItem>
                    </SelectContent>
                  </Select>
                </div>

                <div className="rounded-md border bg-muted/40 p-3 text-xs text-muted-foreground">
                  <div className="mb-1 font-medium text-foreground">
                    {form.cf_mode === "quick" ? "Quick Tunnel" : "Managed Tunnel"}
                  </div>
                  {CF_MODE_HELP[form.cf_mode]}
                </div>

                {form.cf_mode === "managed" && (
                  <>
                    <div className="grid grid-cols-2 gap-3">
                      <div className="space-y-1">
                        <Label className="inline-flex items-center gap-1">
                          根域名<Req />
                          <Tooltip>
                            <TooltipTrigger asChild>
                              <button type="button" aria-label="根域名说明" className="inline-flex cursor-help text-muted-foreground hover:text-foreground">
                                <CircleQuestionMark className="h-3.5 w-3.5" />
                              </button>
                            </TooltipTrigger>
                            <TooltipContent className="max-w-xs">
                              每次绑定只需填写子域名,例如填 app 后得到 app.{form.domain.trim() || "example.com"}。
                            </TooltipContent>
                          </Tooltip>
                        </Label>
                        <Input value={form.domain} onChange={(e) => setForm({ ...form, domain: e.target.value })} placeholder="example.com" />
                      </div>
                      <div className="space-y-1">
                        <Label>Cloudflare API Token<Req /></Label>
                        <Input
                          type="password"
                          value={form.cf_api_token}
                          onChange={(e) => setForm({ ...form, cf_api_token: e.target.value })}
                          placeholder="DNS + Tunnel 编辑权限"
                        />
                      </div>
                    </div>
                    {isEdit && (
                      <p className="text-xs text-muted-foreground">Token 已预填掩码,保持不变即沿用原值;要更换则清空重输。</p>
                    )}
                    <div className="grid grid-cols-2 gap-3">
                      <div className="space-y-1">
                        <Label>账户 ID (Account ID)<Req /></Label>
                        <Input value={form.cf_account_id} onChange={(e) => setForm({ ...form, cf_account_id: e.target.value })} placeholder="Cloudflare 账户 ID" />
                      </div>
                      <div className="space-y-1">
                        <Label>区域 ID (Zone ID)<Req /></Label>
                        <Input value={form.cf_zone_id} onChange={(e) => setForm({ ...form, cf_zone_id: e.target.value })} placeholder="根域名的区域 ID" />
                      </div>
                    </div>

                    <div className="rounded-md border border-blue-500/25 bg-blue-500/5 p-3 text-xs text-muted-foreground">
                      <div className="mb-2 font-medium text-foreground">Cloudflare 参数获取说明</div>
                      <ol className="list-decimal space-y-1 pl-4">
                        <li>
                          进入
                          <a
                            href="https://dash.cloudflare.com/profile/api-tokens"
                            target="_blank"
                            rel="noreferrer"
                            className="mx-1 inline-flex items-center gap-0.5 text-blue-600 hover:underline dark:text-blue-400"
                          >
                            API 令牌页面 <ExternalLink className="h-3 w-3" />
                          </a>
                          ,点击「创建令牌」。
                        </li>
                        <li>为令牌添加「DNS 设置」和「Cloudflare Tunnel」权限,两项都选择「编辑」;其余范围按需选择。</li>
                        <li>保存令牌并复制 Token(Cloudflare 只显示一次),填入上方 API Token。</li>
                        <li>进入根域名页面,向下滚动到「API」卡片,复制「账户 ID」与「区域 ID」填入上方。</li>
                      </ol>
                    </div>
                  </>
                )}
              </>
            )}

            {modalError && <div className="text-sm text-destructive">{modalError}</div>}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setModalOpen(false)} disabled={saving}>取消</Button>
            <Button onClick={submit} disabled={saving}>
              {saving ? <Spinner className="mr-2 h-4 w-4" /> : null}
              {isEdit ? "保存" : "创建"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={proxyOpen}
        onOpenChange={(open) => {
          setProxyOpen(open)
          if (!open) setProxyEditing(null)
        }}
      >
        <DialogContent className="w-[560px] max-w-[calc(100%-2rem)] sm:max-w-none">
          <DialogHeader>
            <DialogTitle>{proxyEditing ? "编辑代理" : "添加代理"}</DialogTitle>
          </DialogHeader>
          <div className="space-y-3 py-2">
            <div className="space-y-1">
              <Label>穿透方案<Req /></Label>
              <Select value={proxySchemeId} onValueChange={setProxySchemeId} disabled={!!proxyEditing}>
                <SelectTrigger className="w-full">
                  <SelectValue placeholder="选择方案" />
                </SelectTrigger>
                <SelectContent>
                  {schemes.filter((s) => s.enabled).map((s) => (
                    <SelectItem key={s.id} value={s.id}>{s.name} ({s.kind})</SelectItem>
                  ))}
                </SelectContent>
              </Select>
              {proxyEditing ? (
                <p className="text-xs text-muted-foreground">方案不可修改,跨方案迁移请删除后重建。</p>
              ) : null}
            </div>
            <div className="space-y-1">
              <Label>节点位置<Req /></Label>
              <Select
                value={proxyForm.node_id}
                onValueChange={(value) => setProxyForm({ ...proxyForm, node_id: value })}
              >
                <SelectTrigger className="w-full">
                  <SelectValue placeholder="选择节点位置" />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="__main__">主服务(本机)</SelectItem>
                  {nodes
                    .filter((n) => n.role === "execution")
                    .map((n) => (
                      <SelectItem key={n.node_id} value={n.node_id}>
                        {n.node_name || n.node_id}
                        {n.connected ? "" : "(离线)"}
                      </SelectItem>
                    ))}
                </SelectContent>
              </Select>
              <p className="text-xs text-muted-foreground">
                代理客户端在此位置运行,暴露的是该位置能访问到的地址和端口。
              </p>
            </div>
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1">
                <Label>内网 IP<Req /></Label>
                <Input
                  value={proxyForm.local_host}
                  onChange={(e) => setProxyForm({ ...proxyForm, local_host: e.target.value })}
                  placeholder="127.0.0.1"
                />
              </div>
              <div className="space-y-1">
                <Label>端口<Req /></Label>
                <Input
                  type="number"
                  value={proxyForm.local_port}
                  onChange={(e) => setProxyForm({ ...proxyForm, local_port: e.target.value })}
                  placeholder="8000"
                />
              </div>
            </div>
            {proxyNeedsSubdomain && (
              <div className="space-y-1">
                <Label>子域名<Req /></Label>
                <div className="flex items-center gap-1">
                  <Input
                    value={proxyForm.subdomain}
                    onChange={(e) => setProxyForm({ ...proxyForm, subdomain: e.target.value })}
                    placeholder="app"
                    disabled={!proxyDomain}
                  />
                  <span className="whitespace-nowrap text-sm text-muted-foreground">.{proxyDomain || "?"}</span>
                </div>
                {!proxyDomain ? (
                  <p className="text-xs text-amber-600">该方案未配置根域名,请先编辑方案补上。</p>
                ) : (
                  <p className="text-xs text-muted-foreground">
                    公网地址:https://{proxyForm.subdomain.trim() || "app"}.{proxyDomain}
                  </p>
                )}
                {proxyEditing && proxyEditing.hostname && proxyForm.subdomain.trim() &&
                  `${proxyForm.subdomain.trim()}.${proxyDomain}` !== proxyEditing.hostname ? (
                  <p className="text-xs text-amber-600">子域名变更会重建 DNS 记录,切换期间该地址可能短暂不可用。</p>
                ) : null}
              </div>
            )}
            {proxyError && <div className="text-sm text-destructive">{proxyError}</div>}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setProxyOpen(false)} disabled={proxySaving}>取消</Button>
            <Button onClick={submitProxy} disabled={proxySaving}>
              {proxySaving ? <Spinner className="mr-2 h-4 w-4" /> : null}
              {proxyEditing ? "保存" : "添加"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog open={!!confirmRow} onOpenChange={(o) => !o && setConfirmRow(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>删除方案「{confirmRow?.name}」?</AlertDialogTitle>
            <AlertDialogDescription>
              仍有运行中绑定的方案不能删除,请先关闭其绑定。此操作不可撤销。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={!!deleteLoadingId}>取消</AlertDialogCancel>
            <AlertDialogAction onClick={confirmDelete} disabled={!!deleteLoadingId}>
              {deleteLoadingId ? <Spinner className="mr-2 h-4 w-4" /> : null}
              删除
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </AdminPage>
  )
}
