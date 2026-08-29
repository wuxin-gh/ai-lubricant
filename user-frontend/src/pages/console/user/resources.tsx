import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import {
  listInstances,
  createInstance,
  updateInstance,
  deleteInstance,
  listCdpClients,
  createCdpClient,
  rotateCdpToken,
  revokeCdpToken,
  updateCdpClient,
  deleteCdpClient,
  getCdpConnectionInfo,
  getCdpInstanceSessions,
  listDetails,
  createMailAccount,
  createMailAddress,
  queryMailMessages,
  getBuiltinMcpIntegration,
  formatExternalMcpConfig,
  type BuiltinMcpIntegration,
  updateDetail,
  deleteDetail,
  listExternalOpenings,
  createExternalOpening,
  rotateToken,
  setTokenStatus,
  deleteToken,
  mintPairingCode,
  listInstanceDevices,
  revokeDevice,
  type BuiltinToolInstance,
  type BuiltinToolToken,
  type CdpClient,
  type CdpConnectionInfo,
  type CdpSessionContext,
  type DeviceListRow,
  type MailAccount,
  type MailAddress,
  type MailMessage,
  type ToolKind,
} from "@/api/builtinToolsClient"
import { listAgents, type AgentInstance } from "@/api/agentClient"
import { listMcpInstanceAuthorizations, type McpInstanceAuthorization } from "@/api/mcpClient"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Switch } from "@/components/ui/switch"
import { Badge } from "@/components/ui/badge"
import { Card } from "@/components/ui/card"
import { Spinner } from "@/components/ui/spinner"
import { Textarea } from "@/components/ui/textarea"
import {
  Accordion,
  AccordionContent,
  AccordionItem,
  AccordionTrigger,
} from "@/components/ui/accordion"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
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
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import { Checkbox } from "@/components/ui/checkbox"
import {
  Globe,
  Mail,
  Plus,
  RefreshCw,
  Trash2,
  Copy,
  Wrench,
  Settings,
  Download,
  Share2,
  MonitorSmartphone,
  BookOpen,
  ArrowLeft,
  Search,
  Inbox,
  Smartphone,
} from "lucide-react"
import { toast } from "sonner"
import { cn } from "@/lib/utils"

const TOOL_KINDS: { value: ToolKind; label: string; icon: typeof Globe }[] = [
  { value: "cdp", label: "浏览器", icon: Globe },
  { value: "mail", label: "邮箱", icon: Mail },
  { value: "device", label: "设备控制", icon: Smartphone },
]

function kindMeta(kind: ToolKind) {
  return TOOL_KINDS.find((k) => k.value === kind) ?? TOOL_KINDS[0]
}

async function copyText(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    toast.success("已复制")
  } catch {
    toast.error("复制失败，请手动选择")
  }
}

// =============================================================================
// 一次性明文弹框（连接 token / 对外开放 token 共用）
// =============================================================================

function OneTimeSecretDialog({
  title,
  secret,
  onClose,
}: {
  title: string
  secret: string | null
  onClose: () => void
}) {
  return (
    <Dialog open={!!secret} onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="max-w-xl overflow-x-hidden">
        <DialogHeader className="gap-3">
          <div className="flex size-11 items-center justify-center rounded-full bg-amber-500/10 text-amber-600 dark:text-amber-400">
            <Wrench className="size-5" />
          </div>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>
            完整内容只显示这一次。关闭前请复制并保存到安全的位置。
          </DialogDescription>
        </DialogHeader>
        <div className="rounded-lg border border-amber-500/20 bg-amber-500/5 p-3">
          <div className="mb-2 text-xs font-medium text-amber-700 dark:text-amber-300">一次性凭据</div>
          <Textarea readOnly rows={3} value={secret ?? ""} className="resize-none border-amber-500/20 bg-background font-mono text-xs" />
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>
            我已保存
          </Button>
          <Button onClick={() => secret && void copyText(secret)}>
            <Copy className="size-4" />
            复制完整内容
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// =============================================================================
// 页面主体
// =============================================================================

export function UserToolsPage({ embedded = false }: { embedded?: boolean } = {}) {
  const [activeKind, setActiveKind] = useState<ToolKind>("cdp")
  const [instances, setInstances] = useState<BuiltinToolInstance[]>([])
  const [loading, setLoading] = useState(false)
  const [createOpen, setCreateOpen] = useState(false)
  const [newName, setNewName] = useState("")
  const [creating, setCreating] = useState(false)
  const [toDelete, setToDelete] = useState<BuiltinToolInstance | null>(null)
  const [mailCreateOpen, setMailCreateOpen] = useState(false)
  // 设备配对由页面级发起（不经「新建实例」弹窗），容器实例按需创建后再打开配对框。
  const [devicePairOpen, setDevicePairOpen] = useState(false)
  const [devicePairInstance, setDevicePairInstance] = useState<BuiltinToolInstance | null>(null)
  const [preparingPair, setPreparingPair] = useState(false)
  // 连接信息是全局的（CDP 桥接地址 + 扩展下载地址），不属于某个实例。
  // 在页面级取一次下发给各 CdpInstanceCard，避免每张卡片各自拉一遍造成 N 次重复请求。
  const [connInfo, setConnInfo] = useState<CdpConnectionInfo | null>(null)
  const [principalAuth, setPrincipalAuth] = useState<Record<string, McpInstanceAuthorization[]>>({})

  useEffect(() => {
    getCdpConnectionInfo().then(setConnInfo).catch(() => setConnInfo(null))
    listMcpInstanceAuthorizations().then((data) => setPrincipalAuth(data.instances)).catch(() => setPrincipalAuth({}))
  }, [])

  const reload = useCallback(async () => {
    setLoading(true)
    try {
      const { instances } = await listInstances(activeKind)
      setInstances(instances)
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "加载失败")
    } finally {
      setLoading(false)
    }
  }, [activeKind])

  useEffect(() => {
    void reload()
  }, [reload])

  const handleCreate = async () => {
    if (!newName.trim()) {
      toast.error("请填写名称")
      return
    }
    setCreating(true)
    try {
      await createInstance({ tool_kind: activeKind, name: newName.trim() })
      toast.success("已创建")
      setCreateOpen(false)
      setNewName("")
      await reload()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "创建失败")
    } finally {
      setCreating(false)
    }
  }

  // 设备控制的入口动作是「配对设备」，不是「新建实例」——用户心里的对象是手机，
  // 容器实例只是归属载体，没有就顺手建一个，不让用户先理解一层它不关心的概念。
  const startDevicePairing = async () => {
    setPreparingPair(true)
    try {
      let target = instances[0] ?? null
      if (!target) {
        target = await createInstance({ tool_kind: "device", name: "我的设备" })
        await reload()
      }
      setDevicePairInstance(target)
      setDevicePairOpen(true)
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "无法开始配对")
    } finally {
      setPreparingPair(false)
    }
  }

  const handleDelete = async () => {
    if (!toDelete) return
    try {
      await deleteInstance(toDelete.id)
      toast.success("已删除")
      setToDelete(null)
      await reload()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "删除失败")
    }
  }

  const primaryAction = () => {
    if (activeKind === "device") return void startDevicePairing()
    if (activeKind === "mail") return setMailCreateOpen(true)
    setCreateOpen(true)
  }

  const primaryLabel =
    activeKind === "device" ? "配对设备" : `新建${kindMeta(activeKind).label}${activeKind === "mail" ? "服务" : ""}`

  const meta = kindMeta(activeKind)
  const Icon = meta.icon

  return (
    <div className={embedded ? "flex flex-col gap-4" : "flex flex-col gap-4 py-4"}>
      {!embedded && <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <Wrench className="size-5" />
          <h1 className="text-lg font-semibold">我的工具</h1>
        </div>
        <div className="flex items-center gap-2">
          <Button variant="outline" size="sm" onClick={() => void reload()} disabled={loading}>
            <RefreshCw className="size-4" />
            刷新
          </Button>
          <Button size="sm" onClick={primaryAction} disabled={preparingPair}>
            {preparingPair ? <Spinner className="size-4" /> : <Plus className="size-4" />}
            {primaryLabel}
          </Button>
        </div>
      </div>}

      {embedded && <div className="flex flex-wrap items-center justify-between gap-3"><div><div className="text-sm font-medium">浏览器、邮箱与设备工具</div><p className="text-xs text-muted-foreground">在这里直接管理实例、浏览器客户端、邮箱账户、已配对手机；对外 MCP 授权在 MCP 用户管理中配置。</p></div><div className="flex gap-2"><Button variant="outline" size="sm" onClick={() => void reload()} disabled={loading}><RefreshCw className="size-4" />刷新</Button><Button size="sm" onClick={primaryAction} disabled={preparingPair}>{preparingPair ? <Spinner className="size-4" /> : <Plus className="size-4" />}{primaryLabel}</Button></div></div>}

      <p className="text-sm text-muted-foreground">
        内置工具是你自己拥有的实例。浏览器实例是一个容器，下面挂多个浏览器客户端，每个客户端连一个
        Chrome 扩展；邮箱实例配一个账户 + 若干转发别名。若要授权给外部客户端或 Agent，请在 MCP 页面打开「管理 MCP 用户」，再添加对应实例及子项。
      </p>

      <Tabs orientation="horizontal" value={activeKind} onValueChange={(v) => setActiveKind(v as ToolKind)}>
        <TabsList className="flex-row flex-nowrap">
          {TOOL_KINDS.map((k) => {
            const KIcon = k.icon
            return (
              <TabsTrigger key={k.value} value={k.value}>
                <KIcon className="size-4" />
                {k.label}
              </TabsTrigger>
            )
          })}
        </TabsList>
      </Tabs>

      {loading ? (
        <div className="flex items-center justify-center py-12">
          <Spinner className="size-6" />
        </div>
      ) : instances.length === 0 ? (
        <Card className="flex flex-col items-center gap-2 py-12 text-center">
          <Icon className="size-8 text-muted-foreground" />
          {activeKind === "device" ? (
            <>
              <p className="text-sm text-muted-foreground">
                还没有配对手机。点下面的按钮生成配对码，在手机 App 里填地址与配对码即可。
              </p>
              <Button size="sm" className="mt-1" onClick={() => void startDevicePairing()} disabled={preparingPair}>
                {preparingPair ? <Spinner className="size-4" /> : <Smartphone className="size-4" />}
                配对设备
              </Button>
            </>
          ) : (
            <p className="text-sm text-muted-foreground">
              还没有{meta.label}实例，点右上角新建一个。
            </p>
          )}
        </Card>
      ) : (
        <div className="flex flex-col gap-3">
          {instances.map((inst) => {
            if (activeKind === "cdp")
              return (
                <CdpInstanceCard
                  key={inst.id}
                  instance={inst}
                  connInfo={connInfo}
                  principalAuthorizations={principalAuth[String(inst.id)] || []}
                  onDelete={() => setToDelete(inst)}
                  onRenamed={() => void reload()}
                />
              )
            if (activeKind === "device")
              return (
                <DeviceInstanceCard
                  key={inst.id}
                  instance={inst}
                  onDelete={() => setToDelete(inst)}
                  onRenamed={() => void reload()}
                />
              )
            return (
              <MailInstanceCard
                key={inst.id}
                instance={inst}
                principalAuthorizations={principalAuth[String(inst.id)] || []}
                onDelete={() => setToDelete(inst)}
                onRenamed={() => void reload()}
              />
            )
          })}
        </div>
      )}

      {devicePairInstance && (
        <DevicePairingDialog
          instance={devicePairInstance}
          open={devicePairOpen}
          onOpenChange={setDevicePairOpen}
          onPaired={() => void reload()}
        />
      )}

      <Dialog open={createOpen} onOpenChange={setCreateOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>新建{meta.label}</DialogTitle>
          </DialogHeader>
          <div className="flex flex-col gap-2">
            <Label htmlFor="inst-name">名称</Label>
            <Input
              id="inst-name"
              value={newName}
              onChange={(e) => setNewName(e.target.value)}
              placeholder={activeKind === "cdp" ? "我的浏览器" : "我的邮箱"}
            />
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setCreateOpen(false)}>
              取消
            </Button>
            <Button onClick={() => void handleCreate()} disabled={creating}>
              {creating && <Spinner className="mr-2 size-4" />}
              创建
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog open={!!toDelete} onOpenChange={(o) => !o && setToDelete(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>删除实例</AlertDialogTitle>
            <AlertDialogDescription>
              删除「{toDelete?.name}」会同时移除它的所有客户端、账户、明细与 token，且不可恢复。确认删除？
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>取消</AlertDialogCancel>
            <AlertDialogAction onClick={() => void handleDelete()}>删除</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      <MailCreateDialog
        open={mailCreateOpen}
        onOpenChange={setMailCreateOpen}
        onCreated={() => void reload()}
      />
    </div>
  )
}

export default UserToolsPage

// =============================================================================
// CDP 实例卡片（容器）：设置 + 客户端子卡片 + 连接配置 + 实时会话
// =============================================================================

function CdpInstanceCard({
  instance,
  connInfo,
  principalAuthorizations,
  onDelete,
  onRenamed,
}: {
  instance: BuiltinToolInstance
  connInfo: CdpConnectionInfo | null
  principalAuthorizations: McpInstanceAuthorization[]
  onDelete: () => void
  onRenamed: () => void
}) {
  const [clients, setClients] = useState<CdpClient[]>([])
  const [sessions, setSessions] = useState<CdpSessionContext[]>([])
  const [loading, setLoading] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [tutorialOpen, setTutorialOpen] = useState(false)
  const [createClientOpen, setCreateClientOpen] = useState(false)
  const [detailClientId, setDetailClientId] = useState<number | null>(null)
  const [newClientName, setNewClientName] = useState("")
  const [addingClient, setAddingClient] = useState(false)
  const [oneTimeToken, setOneTimeToken] = useState<string | null>(null)
  const [clientToDelete, setClientToDelete] = useState<CdpClient | null>(null)
  const [settingsClient, setSettingsClient] = useState<CdpClient | null>(null)

  const loadClients = useCallback(async () => {
    setLoading(true)
    try {
      const { details } = await listCdpClients(instance.id)
      setClients(details)
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "加载客户端失败")
    } finally {
      setLoading(false)
    }
  }, [instance.id])

  const loadSessions = useCallback(async () => {
    try {
      const { contexts } = await getCdpInstanceSessions(instance.id)
      setSessions(contexts)
    } catch {
      // 会话是实时快照，失败不打扰用户（driver 可能未初始化）。
      setSessions([])
    }
  }, [instance.id])

  useEffect(() => {
    void loadClients()
  }, [loadClients])

  // 实时会话只在挂载时拉一次，需要最新数据用列表上的刷新按钮。
  useEffect(() => {
    void loadSessions()
  }, [loadSessions])

  // client_id → 实时 client 状态。
  const liveByClientId = useMemo(() => {
    const map = new Map<string, NonNullable<CdpSessionContext["clients"]>[number]>()
    for (const ctx of sessions) {
      for (const c of ctx.clients ?? []) map.set(String(c.client_id), c)
    }
    return map
  }, [sessions])

  const handleAddClient = async () => {
    if (!newClientName.trim()) {
      toast.error("请填写客户端名称")
      return
    }
    setAddingClient(true)
    try {
      const { token } = await createCdpClient(instance.id, newClientName.trim())
      setNewClientName("")
      setCreateClientOpen(false)
      setOneTimeToken(token)
      await loadClients()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "创建客户端失败")
    } finally {
      setAddingClient(false)
    }
  }

  const handleRotate = async (c: CdpClient) => {
    try {
      const { token } = await rotateCdpToken(c.id)
      setOneTimeToken(token)
      await loadClients()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "轮换失败")
    }
  }

  const handleRevoke = async (c: CdpClient) => {
    try {
      await revokeCdpToken(c.id)
      toast.success("已撤销，连接将断开")
      await loadClients()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "撤销失败")
    }
  }

  const handleToggleClient = async (c: CdpClient, enabled: boolean) => {
    try {
      await updateCdpClient(c.id, { enabled })
      await loadClients()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "更新失败")
    }
  }

  const handleDeleteClient = async () => {
    if (!clientToDelete) return
    try {
      await deleteCdpClient(clientToDelete.id)
      setClientToDelete(null)
      await loadClients()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "删除失败")
    }
  }

  const connectedClientCount = clients.reduce((count, client) => {
    const live = liveByClientId.get(String(client.client_id ?? client.id))
    return count + (live?.connected ? 1 : 0)
  }, 0)
  const openPageCount = clients.reduce((count, client) => {
    const live = liveByClientId.get(String(client.client_id ?? client.id))
    return count + (live?.pages?.length ?? 0)
  }, 0)

  const detailClient = clients.find((c) => c.id === detailClientId) ?? null

  return (
    <Card className="gap-4 p-4 shadow-none">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="flex min-w-0 items-start gap-3">
          <div className="flex size-10 shrink-0 items-center justify-center rounded-full bg-muted">
            <Globe className="size-5" />
          </div>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="truncate font-medium">{instance.name}</span>
              <Badge variant={instance.enabled ? "default" : "secondary"}>
                {instance.enabled ? "启用" : "停用"}
              </Badge>
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
              <span>#{instance.id}</span>
              <span>{clients.length} 个客户端</span>
              <span>{connectedClientCount} 个在线</span>
              <span>{openPageCount} 个网页</span>
            </div>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="outline" size="sm" onClick={() => setTutorialOpen(true)}>
            <BookOpen className="size-4" />
            接入教程
          </Button>
          <Button variant="outline" size="sm" onClick={() => setSettingsOpen(true)}>
            <Settings className="size-4" />
            设置
          </Button>
        </div>
      </div>

      <div className="flex flex-col gap-3 border-t pt-3">
        <div className="flex items-center justify-between gap-2">
          <div>
            <div className="text-sm font-medium">浏览器客户端</div>
            <div className="text-xs text-muted-foreground">点击胶囊查看详情与实时网页</div>
          </div>
          <Button size="sm" variant="outline" onClick={() => setCreateClientOpen(true)}>
            <Plus className="size-4" />
            新建客户端
          </Button>
        </div>

        {loading ? (
          <div className="flex justify-center rounded-md border border-dashed py-8">
            <Spinner className="size-5" />
          </div>
        ) : clients.length === 0 ? (
          <div className="rounded-md border border-dashed px-4 py-8 text-center">
            <MonitorSmartphone className="mx-auto mb-2 size-7 text-muted-foreground" />
            <p className="text-sm font-medium">暂无浏览器客户端</p>
            <p className="mt-1 text-xs text-muted-foreground">
              新建客户端后会一次性显示它的连接 token。
            </p>
          </div>
        ) : (
          <div className="flex flex-wrap gap-2">
            {clients.map((c) => {
              const live = liveByClientId.get(String(c.client_id ?? c.id))
              const connected = !!live?.connected
              const pages = live?.pages?.length ?? 0
              const enabled = c.enabled ?? true
              return (
                <button
                  key={c.id}
                  type="button"
                  onClick={() => setDetailClientId(c.id)}
                  className={cn(
                    "group inline-flex max-w-full items-center gap-1.5 rounded-full border px-3 py-1.5 text-xs transition-colors",
                    !enabled
                      ? "border-dashed border-muted-foreground/40 text-muted-foreground/80 hover:bg-muted/50"
                      : connected
                        ? "border-primary/40 bg-primary/5 text-foreground hover:bg-primary/10"
                        : "border-border bg-muted/40 text-muted-foreground hover:bg-muted",
                  )}
                >
                  <span
                    className={cn(
                      "size-1.5 shrink-0 rounded-full",
                      !enabled
                        ? "bg-muted-foreground/40"
                        : connected
                          ? "bg-primary shadow-[0_0_0_3px_rgba(var(--primary-rgb,99,102,241),0.12)]"
                          : "bg-muted-foreground/40",
                    )}
                  />
                  <MonitorSmartphone className="size-3.5 shrink-0 opacity-70" />
                  <span className="max-w-[12rem] truncate font-medium">
                    {c.name || `客户端 #${c.id}`}
                  </span>
                  <span className="shrink-0 text-muted-foreground/80">
                    {connected ? `${pages} 网页` : "离线"}
                  </span>
                </button>
              )
            })}
          </div>
        )}
      </div>

      <InstanceSettingsDialog
        instance={instance}
        open={settingsOpen}
        onOpenChange={setSettingsOpen}
        onRenamed={onRenamed}
        onDelete={onDelete}
      />

      <OneTimeSecretDialog
        title="浏览器客户端连接 token"
        secret={oneTimeToken}
        onClose={() => setOneTimeToken(null)}
      />

      <CdpTutorialDialog
        connInfo={connInfo}
        open={tutorialOpen}
        onOpenChange={setTutorialOpen}
      />

      <CdpClientCreateDialog
        open={createClientOpen}
        onOpenChange={setCreateClientOpen}
        name={newClientName}
        onNameChange={setNewClientName}
        creating={addingClient}
        onCreate={() => void handleAddClient()}
      />

      <CdpClientDetailDialog
        client={detailClient}
        live={detailClient ? liveByClientId.get(String(detailClient.client_id ?? detailClient.id)) : undefined}
        open={!!detailClient}
        onOpenChange={(open) => !open && setDetailClientId(null)}
        onToggle={(value) => detailClient && void handleToggleClient(detailClient, value)}
        onOpenSettings={(c) => {
          setDetailClientId(null)
          setSettingsClient(c)
        }}
        onRequestDelete={(c) => {
          setDetailClientId(null)
          setClientToDelete(c)
        }}
      />

      <CdpClientSettingsDialog
        client={settingsClient}
        open={!!settingsClient}
        onOpenChange={(o) => !o && setSettingsClient(null)}
        onSaved={() => void loadClients()}
        onRotate={(c) => void handleRotate(c)}
        onRevoke={(c) => void handleRevoke(c)}
      />

      <AlertDialog open={!!clientToDelete} onOpenChange={(o) => !o && setClientToDelete(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>删除客户端</AlertDialogTitle>
            <AlertDialogDescription>
              删除「{clientToDelete?.name}」会立即失效它的连接 token，现有扩展连接将断开。确认删除？
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>取消</AlertDialogCancel>
            <AlertDialogAction onClick={() => void handleDeleteClient()}>删除</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </Card>
  )
}

// =============================================================================
// CDP 客户端胶囊详情：实时网页 + 状态 + 快速操作
// =============================================================================

function CdpClientDetailDialog({
  client,
  live,
  open,
  onOpenChange,
  onToggle,
  onOpenSettings,
  onRequestDelete,
}: {
  client: CdpClient | null
  live: NonNullable<CdpSessionContext["clients"]>[number] | undefined
  open: boolean
  onOpenChange: (open: boolean) => void
  onToggle: (enabled: boolean) => void
  onOpenSettings: (client: CdpClient) => void
  onRequestDelete: (client: CdpClient) => void
}) {
  const connected = !!live?.connected
  const pages = live?.pages ?? []
  const enabled = client?.enabled ?? true
  const agentCount = client?.agent_ids?.length ?? 0

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[90vh] w-[96vw] max-w-6xl overflow-x-hidden overflow-y-auto sm:max-w-6xl">
        <DialogHeader className="gap-3">
          <div className="flex items-start gap-3">
            <div className="flex size-11 shrink-0 items-center justify-center rounded-full bg-muted">
              <MonitorSmartphone className="size-5 text-muted-foreground" />
            </div>
            <div className="min-w-0 flex-1">
              <DialogTitle className="truncate">
                {client?.name || `客户端 #${client?.id ?? "-"}`}
              </DialogTitle>
              <DialogDescription className="flex flex-wrap items-center gap-1.5">
                <span
                  className={cn(
                    "inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium",
                    enabled
                      ? connected
                        ? "bg-primary/10 text-primary"
                        : "bg-muted text-muted-foreground"
                      : "bg-muted-foreground/10 text-muted-foreground",
                  )}
                >
                  <span
                    className={cn(
                      "size-1.5 rounded-full",
                      enabled ? (connected ? "bg-primary" : "bg-muted-foreground/60") : "bg-muted-foreground/40",
                    )}
                  />
                  {!enabled ? "已停用" : connected ? "在线" : "离线"}
                </span>
                {client ? <span className="text-xs">#{client.id}</span> : null}
              </DialogDescription>
            </div>
            {client && (
              <Tooltip>
                <TooltipTrigger asChild>
                  <code className="max-w-[8rem] truncate rounded bg-muted px-2 py-1 text-[10px] text-muted-foreground">
                    {client.token_hint || "token 已撤销"}
                  </code>
                </TooltipTrigger>
                <TooltipContent>{client.token_hint || "连接 token 已撤销"}</TooltipContent>
              </Tooltip>
            )}
          </div>
        </DialogHeader>

        <div className="grid grid-cols-3 gap-2">
          <div className="rounded-lg border bg-muted/30 px-3 py-2 text-center">
            <div className="text-base font-semibold">{pages.length}</div>
            <div className="text-[11px] text-muted-foreground">实时网页</div>
          </div>
          <div className="rounded-lg border bg-muted/30 px-3 py-2 text-center">
            <div className="text-base font-semibold">{agentCount}</div>
            <div className="text-[11px] text-muted-foreground">可操作 Agent</div>
          </div>
          <div className="rounded-lg border bg-muted/30 px-3 py-2 text-center">
            <div className="text-base font-semibold">{enabled ? "开" : "关"}</div>
            <div className="text-[11px] text-muted-foreground">启用状态</div>
          </div>
        </div>

        <div className="rounded-lg border">
          <div className="flex items-center justify-between border-b px-3 py-2">
            <span className="text-sm font-medium">实时网页</span>
          </div>
          {pages.length === 0 ? (
            <p className="px-3 py-6 text-center text-xs text-muted-foreground">
              {connected ? "当前没有打开的网页" : "连接 Chrome 扩展后会显示网页"}
            </p>
          ) : (
            <div className="max-h-56 space-y-1 overflow-y-auto p-1.5">
              {pages.map((p) => (
                <div key={p.id} className="rounded-md px-2 py-1.5 text-xs hover:bg-muted/60">
                  <div className="flex items-center gap-1.5">
                    <span
                      className={cn(
                        "size-1.5 shrink-0 rounded-full",
                        p.active ? "bg-primary" : "bg-muted-foreground/40",
                      )}
                    />
                    <span className="min-w-0 flex-1 truncate font-medium">
                      {p.title || "（无标题）"}
                    </span>
                    {p.active && (
                      <Badge variant="secondary" className="h-4 px-1 text-[9px]">
                        活动
                      </Badge>
                    )}
                  </div>
                  <div
                    className="mt-0.5 truncate pl-3.5 text-[10px] text-muted-foreground"
                    title={p.url || undefined}
                  >
                    {p.url || "-"}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        <DialogFooter className="flex-col gap-2 sm:flex-row sm:justify-between">
          <Button
            variant="ghost"
            size="sm"
            className="text-destructive hover:bg-destructive/10 hover:text-destructive"
            disabled={!client}
            onClick={() => client && onRequestDelete(client)}
          >
            <Trash2 className="size-4" />
            删除客户端
          </Button>
          <div className="flex flex-1 flex-wrap items-center justify-end gap-2">
            <div className="flex items-center gap-2 text-xs text-muted-foreground">
              <span>{enabled ? "已启用" : "已停用"}</span>
              <Switch checked={enabled} onCheckedChange={onToggle} disabled={!client} />
            </div>
            <Button
              variant="outline"
              size="sm"
              disabled={!client}
              onClick={() => client && onOpenSettings(client)}
            >
              <Settings className="size-4" />
              打开设置
            </Button>
            <Button size="sm" onClick={() => onOpenChange(false)}>
              完成
            </Button>
          </div>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// =============================================================================
// CDP 客户端创建弹框
// =============================================================================

function CdpClientCreateDialog({
  open,
  onOpenChange,
  name,
  onNameChange,
  creating,
  onCreate,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  name: string
  onNameChange: (value: string) => void
  creating: boolean
  onCreate: () => void
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="w-[92vw] max-w-xl overflow-x-hidden">
        <DialogHeader className="gap-3">
          <div className="flex size-11 items-center justify-center rounded-full bg-muted">
            <MonitorSmartphone className="size-5 text-muted-foreground" />
          </div>
          <DialogTitle>新建浏览器客户端</DialogTitle>
          <DialogDescription>
            每个客户端对应一个 Chrome 扩展连接。创建成功后会一次性显示它的连接 token。
          </DialogDescription>
        </DialogHeader>
        <div className="flex flex-col gap-2">
          <Label htmlFor="cdp-client-name">客户端名称</Label>
          <Input
            id="cdp-client-name"
            value={name}
            onChange={(e) => onNameChange(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") onCreate()
            }}
            placeholder="例如：办公浏览器"
            autoFocus
          />
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            取消
          </Button>
          <Button onClick={onCreate} disabled={creating || !name.trim()}>
            {creating && <Spinner className="mr-2 size-4" />}
            创建并显示 token
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// =============================================================================
// 设备控制实例卡片：配对码 + 在线设备列表 + 解除配对
// =============================================================================

function DeviceInstanceCard({
  instance,
  onDelete,
  onRenamed,
}: {
  instance: BuiltinToolInstance
  onDelete: () => void
  onRenamed: () => void
}) {
  const [devices, setDevices] = useState<DeviceListRow[]>([])
  const [loading, setLoading] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [pairOpen, setPairOpen] = useState(false)
  const [revokeTarget, setRevokeTarget] = useState<DeviceListRow | null>(null)

  const loadDevices = useCallback(async () => {
    setLoading(true)
    try {
      const { devices: rows } = await listInstanceDevices(instance.id)
      setDevices(rows)
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "加载设备失败")
    } finally {
      setLoading(false)
    }
  }, [instance.id])

  useEffect(() => {
    void loadDevices()
  }, [loadDevices])

  const handleRevoke = async () => {
    if (!revokeTarget) return
    try {
      await revokeDevice(revokeTarget.detail_id)
      toast.success("已解除配对，在线设备将收到断连")
      setRevokeTarget(null)
      await loadDevices()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "解除配对失败")
    }
  }

  const onlineCount = devices.filter((d) => d.online).length

  return (
    <Card className="gap-4 p-4 shadow-none">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="flex min-w-0 items-start gap-3">
          <div className="flex size-10 shrink-0 items-center justify-center rounded-full bg-muted">
            <Smartphone className="size-5" />
          </div>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="truncate font-medium">{instance.name}</span>
              <Badge variant={instance.enabled ? "default" : "secondary"}>
                {instance.enabled ? "启用" : "停用"}
              </Badge>
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
              <span>#{instance.id}</span>
              <span>{devices.length} 台设备</span>
              <span>{onlineCount} 台在线</span>
            </div>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="outline" size="sm" onClick={() => setPairOpen(true)}>
            <Plus className="size-4" />
            配对新设备
          </Button>
          <Button variant="outline" size="sm" onClick={() => setSettingsOpen(true)}>
            <Settings className="size-4" />
            设置
          </Button>
        </div>
      </div>

      <div className="flex flex-col gap-3 border-t pt-3">
        <div>
          <div className="text-sm font-medium">已配对设备</div>
          <div className="text-xs text-muted-foreground">每台设备配对后拿到独立 token，App 落盘后拨号连接。</div>
        </div>

        {loading ? (
          <div className="flex justify-center rounded-md border border-dashed py-8">
            <Spinner className="size-5" />
          </div>
        ) : devices.length === 0 ? (
          <div className="rounded-md border border-dashed px-4 py-8 text-center">
            <Smartphone className="mx-auto mb-2 size-7 text-muted-foreground" />
            <p className="text-sm font-medium">尚未配对设备</p>
            <p className="mt-1 text-xs text-muted-foreground">点击「配对新设备」生成一次性配对码。</p>
          </div>
        ) : (
          <div className="flex flex-col gap-2">
            {devices.map((d) => (
              <div
                key={d.detail_id}
                className={cn(
                  "flex flex-wrap items-center justify-between gap-2 rounded-md border px-3 py-2",
                  !d.enabled && "border-dashed border-muted-foreground/40",
                )}
              >
                <div className="flex min-w-0 items-center gap-2">
                  <span
                    className={cn(
                      "size-1.5 shrink-0 rounded-full",
                      d.enabled
                        ? d.online
                          ? "bg-primary shadow-[0_0_0_3px_rgba(var(--primary-rgb,99,102,241),0.12)]"
                          : "bg-muted-foreground/40"
                        : "bg-muted-foreground/40",
                    )}
                  />
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5">
                      <span className="truncate text-sm font-medium">{d.name || `设备 ${d.device_id.slice(0, 8)}`}</span>
                      <Badge variant={d.online ? "default" : "secondary"} className="px-1.5 py-0 text-[10px]">
                        {d.online ? "在线" : "离线"}
                      </Badge>
                    </div>
                    <div className="mt-0.5 truncate text-xs text-muted-foreground">
                      {d.device_info && typeof d.device_info.model === "string" ? d.device_info.model : d.device_id}
                      {d.capabilities.length > 0 && ` · ${d.capabilities.length} 项能力`}
                      {d.node && (
                        <span className="ml-1">
                          <span className="text-muted-foreground/60"> · </span>
                          <span className="text-muted-foreground">节点 {d.node.name}</span>
                          {d.node.client_version && (
                            <span className="text-muted-foreground/70"> v{d.node.client_version}</span>
                          )}
                          {d.node.can_upgrade && (
                            <Badge variant="secondary" className="ml-1.5 px-1 py-0 text-[10px] text-amber-600 dark:text-amber-400">
                              可升级
                            </Badge>
                          )}
                        </span>
                      )}
                    </div>
                  </div>
                </div>
                <Button
                  variant="ghost"
                  size="sm"
                  className="text-muted-foreground hover:text-destructive"
                  onClick={() => setRevokeTarget(d)}
                >
                  <Trash2 className="size-4" />
                  解除配对
                </Button>
              </div>
            ))}
          </div>
        )}
      </div>

      <InstanceSettingsDialog
        instance={instance}
        open={settingsOpen}
        onOpenChange={setSettingsOpen}
        onRenamed={onRenamed}
        onDelete={onDelete}
      />

      <DevicePairingDialog
        instance={instance}
        open={pairOpen}
        onOpenChange={setPairOpen}
        onPaired={() => void loadDevices()}
      />

      <AlertDialog open={!!revokeTarget} onOpenChange={(v) => !v && setRevokeTarget(null)}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>解除该设备的配对？</AlertDialogTitle>
            <AlertDialogDescription>
              将清除服务端 token 并停用该设备，在线设备会立即收到断连（close 4003）。
              App 需重新配对才能恢复。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>取消</AlertDialogCancel>
            <AlertDialogAction onClick={() => void handleRevoke()}>确认解除</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </Card>
  )
}

// =============================================================================
// 设备配对弹框：生成配对码 + 复制服务器地址 + 三步引导
// =============================================================================

function DevicePairingDialog({
  instance,
  open,
  onOpenChange,
  onPaired,
}: {
  instance: BuiltinToolInstance | null
  open: boolean
  onOpenChange: (v: boolean) => void
  onPaired: () => void
}) {
  const [code, setCode] = useState<string | null>(null)
  const [ttl, setTtl] = useState(0)
  const [label, setLabel] = useState("")
  const [generating, setGenerating] = useState(false)
  // 配对码发出后轮询设备列表，等 App 兑换成功；已知 device_id 快照用来识别「新来的那台」。
  const [knownIds, setKnownIds] = useState<Set<string>>(new Set())
  const [pairedDevice, setPairedDevice] = useState<DeviceListRow | null>(null)

  const origin = typeof window !== "undefined" ? window.location.origin : ""
  const serverAddr = `${origin}/mcp/device-control`
  // localhost / 127.0.0.1 是本机回环：填进手机后指向手机自己，必然连不上。
  // 这是配对失败最常见的原因，直接在这里拦住而不是让用户自己排查。
  const isLoopback = /^https?:\/\/(localhost|127\.0\.0\.1)(:|$)/.test(origin)

  const generate = async () => {
    if (!instance) return
    setGenerating(true)
    try {
      // 先记下当前已有设备，之后出现的新 device_id 就是这次配对上来的。
      try {
        const { devices } = await listInstanceDevices(instance.id)
        setKnownIds(new Set(devices.map((d) => d.device_id)))
      } catch {
        setKnownIds(new Set())
      }
      const { code, ttl } = await mintPairingCode(instance.id, label.trim())
      setCode(code)
      setTtl(ttl)
      setPairedDevice(null)
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "生成配对码失败")
    } finally {
      setGenerating(false)
    }
  }

  // 码在有效期内就轮询，配对成功当场显示出来——不用用户自己去刷新页面找。
  useEffect(() => {
    if (!open || !code || !instance || pairedDevice) return
    let stop = false
    const tick = async () => {
      try {
        const { devices } = await listInstanceDevices(instance.id)
        const fresh = devices.find((d) => !knownIds.has(d.device_id))
        if (fresh && !stop) {
          setPairedDevice(fresh)
          onPaired()
          toast.success(`已配对：${fresh.name || fresh.device_id.slice(0, 12)}`)
        }
      } catch {
        // 轮询失败不打扰用户，下一轮再试。
      }
    }
    const timer = setInterval(() => void tick(), 2000)
    return () => {
      stop = true
      clearInterval(timer)
    }
  }, [open, code, instance, knownIds, pairedDevice, onPaired])

  const copy = (text: string, msg: string) => {
    void navigator.clipboard.writeText(text).then(() => toast.success(msg))
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(v) => {
        onOpenChange(v)
        if (!v) {
          setCode(null)
          setLabel("")
          setPairedDevice(null)
        }
      }}
    >
      <DialogContent className="max-h-[88vh] w-[92vw] max-w-lg overflow-x-hidden overflow-y-auto">
        <DialogHeader>
          <DialogTitle>配对新设备</DialogTitle>
          <DialogDescription>在 Android App 中填写服务器地址与配对码即可。</DialogDescription>
        </DialogHeader>

        <div className="flex flex-col gap-4">
          {!code ? (
            <>
              <div className="flex flex-col gap-1.5">
                <Label>设备名称（可选）</Label>
                <Input
                  value={label}
                  onChange={(e) => setLabel(e.target.value)}
                  placeholder="如 我的手机"
                />
                <p className="text-xs text-muted-foreground">留空则用手机上报的型号命名。</p>
              </div>
              <Button onClick={() => void generate()} disabled={generating || !instance}>
                {generating ? <Spinner className="size-4" /> : <Plus className="size-4" />}
                生成配对码
              </Button>
            </>
          ) : (
            <div className="flex flex-col gap-4">
              {pairedDevice ? (
                <div className="flex items-start gap-3 rounded-md border border-primary/40 bg-primary/5 p-3">
                  <Smartphone className="mt-0.5 size-5 shrink-0 text-primary" />
                  <div className="min-w-0 flex-1">
                    <div className="text-sm font-medium">配对成功</div>
                    <div className="mt-0.5 truncate text-xs text-muted-foreground">
                      {pairedDevice.name || pairedDevice.device_id}
                      {pairedDevice.online ? " · 已在线" : " · 正在连接"}
                    </div>
                  </div>
                </div>
              ) : (
                <div className="flex items-center gap-2 rounded-md border border-dashed p-3 text-xs text-muted-foreground">
                  <Spinner className="size-3.5" />
                  等待手机输入配对码
                </div>
              )}

              <div className="flex flex-col gap-1.5">
                <Label>配对码（{Math.ceil(ttl / 60)} 分钟内有效，只能用一次）</Label>
                <div className="flex items-center gap-2">
                  <code className="min-w-0 flex-1 truncate rounded-md border bg-muted px-3 py-2 text-base font-bold tracking-[0.15em]">
                    {code}
                  </code>
                  <Button
                    variant="outline"
                    size="sm"
                    className="shrink-0"
                    onClick={() => copy(code, "已复制配对码")}
                  >
                    <Copy className="size-4" />
                  </Button>
                </div>
              </div>

              <div className="flex flex-col gap-1.5">
                <Label>服务器地址</Label>
                <div className="flex items-center gap-2">
                  <code className="min-w-0 flex-1 truncate rounded-md border bg-muted px-3 py-2 text-xs">
                    {serverAddr}
                  </code>
                  <Button
                    variant="outline"
                    size="sm"
                    className="shrink-0"
                    onClick={() => copy(serverAddr, "已复制地址")}
                  >
                    <Copy className="size-4" />
                  </Button>
                </div>
                {isLoopback ? (
                  <p className="text-xs text-destructive">
                    这是本机回环地址，手机连不上。请把 localhost 换成电脑的局域网 IP，
                    例如 <code className="rounded bg-muted px-1">http://192.168.1.10:{origin.split(":")[2] || "8001"}/mcp/device-control</code>，
                    并确保手机与电脑在同一网络。
                  </p>
                ) : (
                  <p className="text-xs text-muted-foreground">
                    App 填域名或完整路径都行；旧版本 App 请填上面的完整路径。
                  </p>
                )}
              </div>

              <Button variant="outline" onClick={() => void generate()} disabled={generating}>
                {generating ? <Spinner className="size-4" /> : <RefreshCw className="size-4" />}
                重新生成
              </Button>
            </div>
          )}
        </div>

        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            完成
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// =============================================================================
// CDP 接入教程弹框：下载 + 安装扩展 + 连接说明（只填地址 + token）
// =============================================================================

function CdpTutorialDialog({
  connInfo,
  open,
  onOpenChange,
}: {
  connInfo: CdpConnectionInfo | null
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[88vh] w-[92vw] max-w-3xl overflow-x-hidden overflow-y-auto">
        <DialogHeader className="gap-3">
          <div className="flex size-11 items-center justify-center rounded-full bg-primary/10 text-primary">
            <BookOpen className="size-5" />
          </div>
          <DialogTitle>浏览器接入教程</DialogTitle>
          <DialogDescription>
            完成下面三步即可接入 Chrome。扩展只需要桥接地址和客户端 token。
          </DialogDescription>
        </DialogHeader>

        <div className="space-y-3 text-sm">
          <div className="flex gap-3 rounded-lg border bg-muted/20 p-3">
            <div className="flex size-7 shrink-0 items-center justify-center rounded-full bg-primary text-xs font-semibold text-primary-foreground">1</div>
            <div className="min-w-0 flex-1 space-y-2">
              <div className="font-medium">下载并解压扩展</div>
              <p className="text-xs leading-5 text-muted-foreground">下载扩展压缩包并解压到固定目录，之后不要删除或移动。</p>
              {connInfo ? (
                <Button variant="outline" size="sm" asChild>
                  <a href={connInfo.extension_download_url} download={connInfo.extension_file_name}>
                    <Download className="size-4" />
                    下载 Chrome 扩展
                  </a>
                </Button>
              ) : (
                <div className="flex items-center gap-2 text-xs text-muted-foreground">
                  <Spinner className="size-3.5" />
                  正在加载下载地址
                </div>
              )}
            </div>
          </div>

          <div className="flex gap-3 rounded-lg border bg-muted/20 p-3">
            <div className="flex size-7 shrink-0 items-center justify-center rounded-full bg-primary text-xs font-semibold text-primary-foreground">2</div>
            <div className="min-w-0 flex-1 space-y-1">
              <div className="font-medium">安装到 Chrome</div>
              <p className="text-xs leading-5 text-muted-foreground">
                打开 <code className="rounded bg-muted px-1.5 py-0.5">chrome://extensions</code>，启用“开发者模式”，选择“加载已解压的扩展程序”。
              </p>
            </div>
          </div>

          <div className="flex gap-3 rounded-lg border bg-muted/20 p-3">
            <div className="flex size-7 shrink-0 items-center justify-center rounded-full bg-primary text-xs font-semibold text-primary-foreground">3</div>
            <div className="min-w-0 flex-1 space-y-2">
              <div className="font-medium">填写连接信息</div>
              <p className="text-xs leading-5 text-muted-foreground">打开扩展，填入桥接地址和新建客户端时显示的一次性 token。</p>
              {connInfo && (
                <div className="flex items-center gap-2 rounded-md border bg-background p-2">
                  <code className="min-w-0 flex-1 break-all text-xs">{connInfo.ws_session_url}</code>
                  <Button variant="ghost" size="icon-sm" onClick={() => void copyText(connInfo.ws_session_url)} aria-label="复制桥接地址">
                    <Copy className="size-4" />
                  </Button>
                </div>
              )}
            </div>
          </div>
        </div>

        <DialogFooter>
          <Button onClick={() => onOpenChange(false)}>知道了</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// =============================================================================
// CDP 客户端设置弹框：改名 + 可操作 agent 多选 + 重置/撤销连接 token
// =============================================================================

function CdpClientSettingsDialog({
  client,
  open,
  onOpenChange,
  onSaved,
  onRotate,
  onRevoke,
}: {
  client: CdpClient | null
  open: boolean
  onOpenChange: (open: boolean) => void
  onSaved: () => void
  onRotate: (c: CdpClient) => void
  onRevoke: (c: CdpClient) => void
}) {
  const [agents, setAgents] = useState<AgentInstance[]>([])
  const [name, setName] = useState("")
  const [agentIds, setAgentIds] = useState<number[]>([])
  const [saving, setSaving] = useState(false)
  const [loadingAgents, setLoadingAgents] = useState(false)

  useEffect(() => {
    if (!open || !client) return
    setName(client.name || "")
    setAgentIds(Array.isArray(client.agent_ids) ? client.agent_ids : [])
    setLoadingAgents(true)
    listAgents()
      .then(setAgents)
      .catch(() => setAgents([]))
      .finally(() => setLoadingAgents(false))
  }, [open, client])

  const toggleAgent = (id: number, checked: boolean) => {
    setAgentIds((prev) => (checked ? [...new Set([...prev, id])] : prev.filter((x) => x !== id)))
  }

  const save = async () => {
    if (!client) return
    setSaving(true)
    try {
      await updateCdpClient(client.id, { name: name.trim() || client.name, agent_ids: agentIds })
      toast.success("已保存")
      onSaved()
      onOpenChange(false)
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "保存失败")
    } finally {
      setSaving(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[88vh] w-[92vw] max-w-3xl overflow-x-hidden overflow-y-auto">
        <DialogHeader className="gap-3">
          <div className="flex size-11 items-center justify-center rounded-full bg-muted">
            <MonitorSmartphone className="size-5 text-muted-foreground" />
          </div>
          <DialogTitle>客户端设置</DialogTitle>
          <DialogDescription>
            修改客户端名称、网页对话可用的 Agent，以及连接凭据。
          </DialogDescription>
        </DialogHeader>

        <div className="flex flex-col gap-3">
          <div className="space-y-2 rounded-lg border bg-muted/20 p-3">
            <div className="text-xs font-medium text-muted-foreground">基本信息</div>
            <Label htmlFor="cdp-client-settings-name">客户端名称</Label>
            <Input id="cdp-client-settings-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="客户端名称" />
          </div>

          <div className="space-y-2 rounded-lg border p-3">
            <div className="flex items-center justify-between gap-2">
              <div>
                <div className="text-sm font-medium">可操作 Agent</div>
                <p className="text-xs text-muted-foreground">只有勾选的 Agent 会出现在网页对话面板。</p>
              </div>
              <Badge variant="secondary">已选 {agentIds.length}</Badge>
            </div>
            {loadingAgents ? (
              <div className="flex justify-center py-5">
                <Spinner className="size-5" />
              </div>
            ) : agents.length === 0 ? (
              <p className="py-3 text-center text-xs text-muted-foreground">还没有可用的 Agent</p>
            ) : (
              <div className="flex max-h-52 flex-col gap-1 overflow-y-auto">
                {agents.map((a) => {
                  const checked = agentIds.includes(a.id)
                  return (
                    <label
                      key={a.id}
                      className={cn(
                        "flex cursor-pointer items-center gap-2 rounded-md border px-2.5 py-2 text-sm transition-colors",
                        checked ? "border-primary/30 bg-primary/5" : "border-transparent hover:bg-muted/50",
                      )}
                    >
                      <Checkbox checked={checked} onCheckedChange={(v) => toggleAgent(a.id, v === true)} />
                      <span className="min-w-0 flex-1 truncate">{a.display_name || a.name}</span>
                      {!a.enabled && <Badge variant="outline">停用</Badge>}
                    </label>
                  )
                })}
              </div>
            )}
          </div>

          <div className="space-y-2 rounded-lg border border-amber-500/20 bg-amber-500/5 p-3">
            <div className="text-sm font-medium">连接凭据</div>
            <code className="block w-full break-all rounded-md border border-amber-500/20 bg-background px-2.5 py-2 text-xs">
              {client?.token_hint || "token 已撤销"}
            </code>
            <p className="text-xs leading-5 text-muted-foreground">
              重置会立即失效旧 token 并显示新 token；撤销会断开现有连接并停用客户端。
            </p>
            <div className="flex flex-wrap gap-2">
              <Button
                variant="outline"
                size="sm"
                onClick={() => {
                  if (client) onRotate(client)
                  onOpenChange(false)
                }}
              >
                重置 token
              </Button>
              {client?.token_hint && (
                <Button
                  variant="destructive"
                  size="sm"
                  onClick={() => {
                    if (client) onRevoke(client)
                    onOpenChange(false)
                  }}
                >
                  撤销 token
                </Button>
              )}
            </div>
          </div>
        </div>

        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            取消
          </Button>
          <Button onClick={() => void save()} disabled={saving}>
            {saving && <Spinner className="mr-2 size-4" />}
            保存
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// =============================================================================
// 实例设置弹框（改名 / 启停 / 删除）——CDP、邮箱共用
// =============================================================================

function InstanceSettingsDialog({
  instance,
  open,
  onOpenChange,
  onRenamed,
  onDelete,
}: {
  instance: BuiltinToolInstance
  open: boolean
  onOpenChange: (open: boolean) => void
  onRenamed: () => void
  onDelete: () => void
}) {
  const [name, setName] = useState(instance.name)
  const [enabled, setEnabled] = useState(instance.enabled)
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    setName(instance.name)
    setEnabled(instance.enabled)
  }, [instance, open])

  const save = async () => {
    setSaving(true)
    try {
      await updateInstance(instance.id, { name: name.trim() || instance.name, enabled })
      toast.success("已保存")
      onRenamed()
      onOpenChange(false)
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "保存失败")
    } finally {
      setSaving(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-lg overflow-x-hidden">
        <DialogHeader className="gap-3">
          <div className="flex size-11 items-center justify-center rounded-full bg-muted">
            <Settings className="size-5 text-muted-foreground" />
          </div>
          <DialogTitle>实例设置</DialogTitle>
          <DialogDescription>修改实例名称和可用状态。</DialogDescription>
        </DialogHeader>
        <div className="space-y-3 rounded-lg border bg-muted/20 p-3">
          <div className="flex flex-col gap-1.5">
            <Label htmlFor={`instance-name-${instance.id}`}>名称</Label>
            <Input id={`instance-name-${instance.id}`} value={name} onChange={(e) => setName(e.target.value)} />
          </div>
          <div className="flex items-center justify-between rounded-md border bg-background px-3 py-2.5">
            <div>
              <div className="text-sm font-medium">启用实例</div>
              <div className="text-xs text-muted-foreground">停用后不再接受新的连接或操作</div>
            </div>
            <Switch checked={enabled} onCheckedChange={setEnabled} />
          </div>
        </div>
        <div className="rounded-lg border border-destructive/20 bg-destructive/5 p-3">
          <div className="text-sm font-medium text-destructive">危险操作</div>
          <div className="mt-1 text-xs text-muted-foreground">删除会同时移除该实例下的客户端、账户和 token。</div>
          <Button
            variant="destructive"
            size="sm"
            className="mt-3"
            onClick={() => {
              onOpenChange(false)
              onDelete()
            }}
          >
            <Trash2 className="size-4" />
            删除实例
          </Button>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            取消
          </Button>
          <Button onClick={() => void save()} disabled={saving}>
            {saving && <Spinner className="mr-2 size-4" />}
            保存更改
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// =============================================================================
// 邮箱实例卡片：账户配置 + 转发别名
// =============================================================================

const MAILBOX_TYPES = ["TempMail", "IMAP", "Gmail", "Outlook"]

function MailInstanceCard({
  instance,
  principalAuthorizations,
  onDelete,
  onRenamed,
}: {
  instance: BuiltinToolInstance
  principalAuthorizations: McpInstanceAuthorization[]
  onDelete: () => void
  onRenamed: () => void
}) {
  const [account, setAccount] = useState<MailAccount | null>(null)
  const [addresses, setAddresses] = useState<MailAddress[]>([])
  const [loading, setLoading] = useState(false)
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [accountOpen, setAccountOpen] = useState(false)
  const [addressOpen, setAddressOpen] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const { details } = await listDetails(instance.id)
      const acct = details.find((d) => d.detail_type === "mail_account") as MailAccount | undefined
      setAccount(acct ?? null)
      setAddresses(details.filter((d) => d.detail_type === "mail_address") as MailAddress[])
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "加载邮箱失败")
    } finally {
      setLoading(false)
    }
  }, [instance.id])

  useEffect(() => {
    void load()
  }, [load])

  return (
    <Card className="gap-3 p-4">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <Mail className="size-5 text-muted-foreground" />
          <div>
            <div className="flex items-center gap-2">
              <span className="font-medium">{instance.name}</span>
              <Badge variant={instance.enabled ? "default" : "secondary"}>
                {instance.enabled ? "启用" : "停用"}
              </Badge>
              {account ? (
                <span className="text-xs text-muted-foreground">
                  {account.username || account.display_name}
                </span>
              ) : (
                <span className="text-xs text-amber-600 dark:text-amber-400">未配置账户</span>
              )}
            </div>
            <span className="text-xs text-muted-foreground">#{instance.id}</span>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <Button variant="outline" size="sm" onClick={() => setAccountOpen(true)}>
            <Settings className="size-4" />
            {account ? "邮箱设置" : "配置账户"}
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => setAddressOpen(true)}
            disabled={!account}
          >
            <Inbox className="size-4" />
            转发别名
          </Button>
          <Button variant="ghost" size="icon-sm" onClick={() => setSettingsOpen(true)}>
            <Wrench className="size-4" />
          </Button>
        </div>
      </div>

      {/* 账户参数在「邮箱设置」里可见，卡片不再重复展示；直接给查询功能。 */}
      {loading ? (
        <div className="flex justify-center py-4">
          <Spinner className="size-5" />
        </div>
      ) : account ? (
        <MailMessagesPanel instance={instance} addresses={addresses} />
      ) : (
        <p className="py-3 text-center text-sm text-muted-foreground">
          还没有配置邮箱账户。点「配置账户」填入用户名 / 密码 / 服务器。
        </p>
      )}

      <MailAccountDialog
        instance={instance}
        account={account}
        open={accountOpen}
        onOpenChange={setAccountOpen}
        onSaved={() => void load()}
      />

      <MailAddressDialog
        instance={instance}
        addresses={addresses}
        open={addressOpen}
        onOpenChange={setAddressOpen}
        onSaved={() => void load()}
      />

      <InstanceSettingsDialog
        instance={instance}
        open={settingsOpen}
        onOpenChange={setSettingsOpen}
        onRenamed={onRenamed}
        onDelete={onDelete}
      />
    </Card>
  )
}

// =============================================================================
// 邮箱账户设置弹框：账户表单 + 转发别名列表管理
// =============================================================================

function MailAccountDialog({
  instance,
  account,
  open,
  onOpenChange,
  onSaved,
}: {
  instance: BuiltinToolInstance
  account: MailAccount | null
  open: boolean
  onOpenChange: (open: boolean) => void
  onSaved: () => void
}) {
  const [form, setForm] = useState({
    display_name: "",
    mailbox_type: "TempMail",
    base_url: "",
    username: "",
    mail_suffix: "",
    password: "",
    secret_key: "",
  })
  const [saving, setSaving] = useState(false)
  const secrets = (account?._secrets ?? {}) as Record<string, { state: string }>

  useEffect(() => {
    if (open) {
      setForm({
        display_name: account?.display_name ?? "",
        mailbox_type: account?.mailbox_type ?? "TempMail",
        base_url: account?.base_url ?? "",
        username: account?.username ?? "",
        mail_suffix: account?.mail_suffix ?? "",
        password: "",
        secret_key: "",
      })
    }
  }, [open, account])

  const saveAccount = async () => {
    if (!form.display_name.trim()) {
      toast.error("请填写服务名称")
      return
    }
    setSaving(true)
    try {
      if (account) {
        // 已有账户：走通用 detail update，secret 传空则保留原值。
        const data: Record<string, unknown> = {
          display_name: form.display_name.trim(),
          mailbox_type: form.mailbox_type,
          base_url: form.base_url.trim(),
          username: form.username.trim(),
          mail_suffix: form.mail_suffix.trim(),
        }
        if (form.password) data.password = form.password
        if (form.secret_key) data.secret_key = form.secret_key
        await updateDetail(account.id, { data })
      } else {
        await createMailAccount(instance.id, {
          display_name: form.display_name.trim(),
          mailbox_type: form.mailbox_type,
          base_url: form.base_url.trim() || undefined,
          username: form.username.trim() || undefined,
          mail_suffix: form.mail_suffix.trim() || undefined,
          password: form.password || undefined,
          secret_key: form.secret_key || undefined,
        })
      }
      toast.success("已保存")
      onSaved()
      onOpenChange(false)
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "保存失败")
    } finally {
      setSaving(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[85vh] max-w-lg overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{instance.name} · 邮箱设置</DialogTitle>
          <DialogDescription>配置邮箱账户。转发别名在卡片上的「转发别名」按钮里单独管理。</DialogDescription>
        </DialogHeader>

        <div className="flex flex-col gap-3">
          <div className="grid grid-cols-2 gap-3">
            <div className="flex flex-col gap-1.5">
              <Label>服务名称</Label>
              <Input
                value={form.display_name}
                onChange={(e) => setForm((f) => ({ ...f, display_name: e.target.value }))}
                placeholder="我的邮箱"
              />
            </div>
            <div className="flex flex-col gap-1.5">
              <Label>类型</Label>
              <Select
                value={form.mailbox_type}
                onValueChange={(v) => setForm((f) => ({ ...f, mailbox_type: v }))}
              >
                <SelectTrigger>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {MAILBOX_TYPES.map((t) => (
                    <SelectItem key={t} value={t}>
                      {t}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>
          <div className="flex flex-col gap-1.5">
            <Label>服务器地址</Label>
            <Input
              value={form.base_url}
              onChange={(e) => setForm((f) => ({ ...f, base_url: e.target.value }))}
              placeholder="https://mail.example.com"
            />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label>用户名</Label>
            <Input
              value={form.username}
              onChange={(e) => setForm((f) => ({ ...f, username: e.target.value }))}
              placeholder="user@example.com"
            />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label>邮箱后缀</Label>
            <Input
              value={form.mail_suffix}
              onChange={(e) => setForm((f) => ({ ...f, mail_suffix: e.target.value }))}
              placeholder="example.com"
            />
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div className="flex flex-col gap-1.5">
              <Label>
                密码
                {secrets.password?.state === "set" && (
                  <span className="ml-1 text-xs text-muted-foreground">（已设置，留空不改）</span>
                )}
              </Label>
              <Input
                type="password"
                value={form.password}
                onChange={(e) => setForm((f) => ({ ...f, password: e.target.value }))}
                placeholder={secrets.password?.state === "set" ? "••••••" : "密码"}
              />
            </div>
            <div className="flex flex-col gap-1.5">
              <Label>
                密钥
                {secrets.secret_key?.state === "set" && (
                  <span className="ml-1 text-xs text-muted-foreground">（已设置，留空不改）</span>
                )}
              </Label>
              <Input
                type="password"
                value={form.secret_key}
                onChange={(e) => setForm((f) => ({ ...f, secret_key: e.target.value }))}
                placeholder={secrets.secret_key?.state === "set" ? "••••••" : "可选"}
              />
            </div>
          </div>
        </div>

        <DialogFooter>
          <Button onClick={() => void saveAccount()} disabled={saving}>
            {saving && <Spinner className="mr-2 size-4" />}
            保存账户
          </Button>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            取消
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// =============================================================================
// 转发别名弹框（从账户设置里拆出，独立管理 mail_address 明细）
// =============================================================================

function MailAddressDialog({
  instance,
  addresses,
  open,
  onOpenChange,
  onSaved,
}: {
  instance: BuiltinToolInstance
  addresses: MailAddress[]
  open: boolean
  onOpenChange: (open: boolean) => void
  onSaved: () => void
}) {
  const [newAddress, setNewAddress] = useState("")
  const [newSource, setNewSource] = useState("")
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    if (open) {
      setNewAddress("")
      setNewSource("")
    }
  }, [open])

  const addAddress = async () => {
    if (!newAddress.trim()) {
      toast.error("请填写别名地址")
      return
    }
    setBusy(true)
    try {
      await createMailAddress(instance.id, {
        address: newAddress.trim(),
        source_address: newSource.trim() || undefined,
      })
      setNewAddress("")
      setNewSource("")
      onSaved()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "添加失败")
    } finally {
      setBusy(false)
    }
  }

  const removeAddress = async (a: MailAddress) => {
    try {
      await deleteDetail(a.id)
      onSaved()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "删除失败")
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[85vh] max-w-4xl sm:max-w-4xl overflow-hidden">
        <DialogHeader>
          <DialogTitle>{instance.name} · 转发别名</DialogTitle>
          <DialogDescription>
            管理可查询的邮箱别名。查询时输入别名会自动替换为对应的实际来源邮箱。
          </DialogDescription>
        </DialogHeader>

        <div className="flex flex-col gap-2">
          {addresses.length === 0 ? (
            <p className="text-xs text-muted-foreground">还没有转发别名。</p>
          ) : (
            <div className="flex max-h-[55vh] flex-col gap-1 overflow-y-auto">
              {addresses.map((a) => (
                <div
                  key={a.id}
                  className="flex items-center gap-2 rounded border px-2 py-1.5 text-sm"
                >
                  <span className="flex-1 truncate">{a.address}</span>
                  {a.source_address && (
                    <span className="text-xs text-muted-foreground">← {a.source_address}</span>
                  )}
                  <Button variant="ghost" size="icon-sm" onClick={() => void removeAddress(a)}>
                    <Trash2 className="size-4" />
                  </Button>
                </div>
              ))}
            </div>
          )}
          <div className="flex items-end gap-2 border-t pt-3">
            <div className="flex flex-1 flex-col gap-1">
              <Label className="text-xs">别名地址</Label>
              <Input
                value={newAddress}
                onChange={(e) => setNewAddress(e.target.value)}
                placeholder="alias@example.com"
                className="h-8"
              />
            </div>
            <div className="flex flex-1 flex-col gap-1">
              <Label className="text-xs">来源地址（可选）</Label>
              <Input
                value={newSource}
                onChange={(e) => setNewSource(e.target.value)}
                placeholder="source@example.com"
                className="h-8"
              />
            </div>
            <Button size="sm" onClick={() => void addAddress()} disabled={busy}>
              <Plus className="size-4" />
              添加
            </Button>
          </div>
        </div>

        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            关闭
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// =============================================================================
// 邮件解析辅助（从 admin 市场 MailMessagesPanel 搬来，纯前端 MIME/字段解析）
// =============================================================================

function decodeMimeEncodedWord(value: string): string {
  if (!value) return ""
  return value.replace(/=\?([^?]+)\?([bBqQ])\?([^?]*)\?=/g, (_m, charset: string, encoding: string, text: string) => {
    try {
      const enc = encoding.toLowerCase()
      let ascii = ""
      if (enc === "b") {
        ascii = atob(text)
      } else {
        ascii = text.replace(/_/g, " ").replace(/=([0-9A-Fa-f]{2})/g, (_h, hex: string) => String.fromCharCode(parseInt(hex, 16)))
      }
      const bytes = new Uint8Array(ascii.length)
      for (let i = 0; i < ascii.length; i++) bytes[i] = ascii.charCodeAt(i)
      return new TextDecoder(charset).decode(bytes)
    } catch {
      return text
    }
  })
}

function readMimeHeader(raw: string, name: string): string {
  if (!raw) return ""
  const headerSection = raw.split(/\r?\n\r?\n/, 1)[0] || ""
  const lines = headerSection.split(/\r?\n/)
  for (let i = 0; i < lines.length; i++) {
    const m = lines[i].match(new RegExp(`^${name}:\\s*(.*)$`, "i"))
    if (!m) continue
    let value = m[1]
    let j = i + 1
    while (j < lines.length && /^\s/.test(lines[j])) {
      value += " " + lines[j].trim()
      j++
    }
    return decodeMimeEncodedWord(value.trim())
  }
  return ""
}

function mailSender(row: Record<string, any>): { name: string; email: string } {
  const direct = row.from || row.sender || row.from_address
  if (direct && typeof direct === "string") {
    const bracket = direct.match(/<([^>]+)>/)
    const email = bracket ? bracket[1] : (direct.match(/[\w.+-]+@[\w.-]+/) || [""])[0]
    const name = direct.replace(/<[^>]+>/, "").replace(/^"|"$/g, "").trim() || email
    return { name, email }
  }
  const value = readMimeHeader(row.raw_content || row.raw || "", "From")
  if (!value) return { name: "", email: "" }
  const bracket = value.match(/<([^>]+)>/)
  const email = bracket ? bracket[1] : (value.match(/[\w.+-]+@[\w.-]+/) || [""])[0]
  const name = value.replace(/<[^>]+>/, "").replace(/^"|"$/g, "").trim() || email
  return { name, email }
}

function formatMailDate(row: Record<string, any>): string {
  const direct = row.date || row.created_at || row.received_at || row.time
  const candidate = typeof direct === "string" && direct ? direct : readMimeHeader(row.raw_content || row.raw || "", "Date")
  if (!candidate) return "-"
  const d = new Date(candidate)
  if (isNaN(d.getTime())) return candidate
  const pad = (n: number) => String(n).padStart(2, "0")
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

function withBaseTargetBlank(html: string): string {
  if (!html) return html
  const cleaned = html
    .replace(/<meta[^>]*charset[^>]*>/gi, "")
    .replace(/<meta[^>]*http-equiv=["']?content-type["']?[^>]*>/gi, "")
  const inject = '<meta charset="utf-8"><base target="_blank">'
  if (/<head[^>]*>/i.test(cleaned)) return cleaned.replace(/<head[^>]*>/i, (m) => `${m}${inject}`)
  if (/<html[^>]*>/i.test(cleaned)) return cleaned.replace(/<html[^>]*>/i, (m) => `${m}<head>${inject}</head>`)
  return `${inject}${cleaned}`
}

// =============================================================================
// 用户侧邮件查询面板（折叠框内）：地址/关键词实时查询 + 分页 + 正文查看
// 交互复用 admin 市场 MailMessagesPanel，数据层换成用户侧 queryMailMessages。
// =============================================================================

function MailMessagesPanel({
  instance,
  addresses,
}: {
  instance: BuiltinToolInstance
  addresses: MailAddress[]
}) {
  const [mailAddress, setMailAddress] = useState("")
  const [keyword, setKeyword] = useState("")
  const [page, setPage] = useState(1)
  const [messages, setMessages] = useState<MailMessage[]>([])
  const [loading, setLoading] = useState(false)
  const [loaded, setLoaded] = useState(false)
  const [viewing, setViewing] = useState<MailMessage | null>(null)
  const [bodyMode, setBodyMode] = useState<"raw" | "html">("html")
  const searchSequence = useRef(0)

  const queryMessages = useCallback(
    async (nextPage = 1) => {
      const sequence = ++searchSequence.current
      setLoading(true)
      try {
        const data = await queryMailMessages(instance.id, {
          address: mailAddress || undefined,
          keyword: keyword || undefined,
          limit: 20,
          offset: (nextPage - 1) * 20,
        })
        if (sequence !== searchSequence.current) return
        setMessages(data.messages || [])
        setPage(nextPage)
        setLoaded(true)
      } catch (e) {
        if (sequence !== searchSequence.current) return
        toast.error(e instanceof Error ? e.message : "加载当前邮件失败")
      } finally {
        if (sequence === searchSequence.current) setLoading(false)
      }
    },
    [instance.id, mailAddress, keyword],
  )

  const viewingSender = viewing ? mailSender(viewing as Record<string, any>) : null
  const viewingDateLabel = viewing ? formatMailDate(viewing as Record<string, any>) : ""
  const viewingFromLabel = viewingSender
    ? viewingSender.email
      ? viewingSender.name && viewingSender.name !== viewingSender.email
        ? `${viewingSender.name} <${viewingSender.email}>`
        : viewingSender.email
      : "-"
    : "-"

  const addressMatches = addresses.filter((item) =>
    String(item.address ?? "").toLowerCase().includes(mailAddress.toLowerCase()),
  )

  return (
    <div className="flex flex-col gap-3">
      {!viewing && (
        <div className="flex flex-wrap items-center gap-2">
          <div className="min-w-[280px] flex-1">
            <Input
              value={mailAddress}
              onChange={(e) => setMailAddress(e.target.value)}
              placeholder="邮箱地址（留空查全部）"
              list={`mail-address-suggestions-${instance.id}`}
              onKeyDown={(e) => {
                if (e.key === "Enter") void queryMessages(1)
              }}
            />
            <datalist id={`mail-address-suggestions-${instance.id}`}>
              {addressMatches.map((item) => (
                <option key={String(item.address)} value={String(item.address)}>
                  {item.address === item.source_address
                    ? String(item.address)
                    : `${item.address}（替换为 ${item.source_address}）`}
                </option>
              ))}
            </datalist>
          </div>
          <Input
            value={keyword}
            onChange={(e) => setKeyword(e.target.value)}
            placeholder="关键词（可选）"
            className="w-[180px]"
            onKeyDown={(e) => {
              if (e.key === "Enter") void queryMessages(1)
            }}
          />
          <Button disabled={loading} onClick={() => void queryMessages(1)}>
            {loading ? <Spinner className="mr-1 size-4" /> : <Search className="size-4" />}
            搜索
          </Button>
        </div>
      )}

      {viewing ? (
        <div className="flex flex-col gap-2" style={{ height: "calc(85vh - 220px)" }}>
          <div className="flex flex-wrap items-center gap-2">
            <Button variant="outline" size="icon-sm" onClick={() => setViewing(null)}>
              <ArrowLeft className="size-4" />
            </Button>
            <span className="font-medium">
              {String(viewing.subject || viewing.title || "（无主题）")}
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-1">
            <Badge variant="secondary">发件人：{viewingFromLabel}</Badge>
            <Badge variant="outline">
              收件：{String(viewing.received_address || viewing.requested_address || mailAddress || "-")}
            </Badge>
            <Badge variant="outline">{viewingDateLabel}</Badge>
          </div>
          <div className="flex flex-wrap items-center justify-end gap-2">
            <ToggleGroup
              type="single"
              variant="outline"
              size="sm"
              value={bodyMode}
              onValueChange={(v) => {
                if (v) setBodyMode(v as "raw" | "html")
              }}
            >
              <ToggleGroupItem value="html">渲染 HTML</ToggleGroupItem>
              <ToggleGroupItem value="raw">显示原文</ToggleGroupItem>
            </ToggleGroup>
          </div>
          <div className="min-h-0 flex-1 overflow-hidden rounded border">
            {bodyMode === "html" ? (
              viewing.html_content ? (
                <iframe
                  title="邮件 HTML 预览"
                  sandbox="allow-popups allow-popups-to-escape-sandbox"
                  srcDoc={withBaseTargetBlank(String(viewing.html_content))}
                  style={{ width: "100%", height: "100%", border: "none" }}
                />
              ) : viewing.text_content ? (
                <pre className="m-0 h-full overflow-auto whitespace-pre-wrap break-words p-3 text-sm">
                  {String(viewing.text_content)}
                </pre>
              ) : (
                <p className="p-4 text-center text-sm text-muted-foreground">
                  邮件不含正文，可切换「显示原文」查看
                </p>
              )
            ) : (
              <pre className="m-0 h-full overflow-auto whitespace-pre-wrap break-words p-3 text-xs">
                {String(viewing.raw_content || viewing.raw || viewing.content || viewing.body || "（无原文内容）")}
              </pre>
            )}
          </div>
        </div>
      ) : messages.length === 0 ? (
        <p className="py-6 text-center text-sm text-muted-foreground">
          {loaded ? "没有邮件" : loading ? "正在实时查询..." : "点「搜索」实时查询当前邮件"}
        </p>
      ) : (
        <TooltipProvider>
          <div className="max-h-[420px] overflow-y-auto rounded-md border">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="w-[200px]">发送者</TableHead>
                <TableHead className="w-[200px]">邮箱</TableHead>
                <TableHead>主题</TableHead>
                <TableHead className="w-[150px]">发送时间</TableHead>
                <TableHead className="w-[70px]">操作</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {messages.map((row, index) => {
                const s = mailSender(row as Record<string, any>)
                const senderLabel = s.email
                  ? s.name && s.name !== s.email
                    ? `${s.name} <${s.email}>`
                    : s.email
                  : "-"
                const address = String(row.received_address || row.requested_address || mailAddress || "-")
                const subject = String(row.subject || row.title || "（无主题）")
                const dateLabel = formatMailDate(row as Record<string, any>)
                return (
                  <TableRow key={String(row.id || row.message_id || `${page}-${index}`)}>
                    <TableCell className="max-w-[200px] truncate">
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <span className="block truncate">{senderLabel}</span>
                        </TooltipTrigger>
                        <TooltipContent>{senderLabel}</TooltipContent>
                      </Tooltip>
                    </TableCell>
                    <TableCell className="max-w-[200px] truncate">
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <span className="block truncate">{address}</span>
                        </TooltipTrigger>
                        <TooltipContent>{address}</TooltipContent>
                      </Tooltip>
                    </TableCell>
                    <TableCell className="max-w-[300px] truncate">
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <span className="block truncate">{subject}</span>
                        </TooltipTrigger>
                        <TooltipContent>{subject}</TooltipContent>
                      </Tooltip>
                    </TableCell>
                    <TableCell className="truncate">{dateLabel}</TableCell>
                    <TableCell>
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={() => {
                          setViewing(row)
                          setBodyMode("html")
                        }}
                      >
                        查看
                      </Button>
                    </TableCell>
                  </TableRow>
                )
              })}
            </TableBody>
          </Table>
          </div>
        </TooltipProvider>
      )}

      {!viewing && messages.length > 0 && (
        <div className="flex items-center gap-2">
          <Button variant="outline" size="sm" disabled={page <= 1 || loading} onClick={() => void queryMessages(page - 1)}>
            上一页
          </Button>
          <span className="text-sm text-muted-foreground">第 {page} 页</span>
          <Button
            variant="outline"
            size="sm"
            disabled={messages.length < 20 || loading}
            onClick={() => void queryMessages(page + 1)}
          >
            下一页
          </Button>
        </div>
      )}
    </div>
  )
}

// =============================================================================
// 新建邮箱弹框：一步填实例名 + 账户配置（建实例后立即建 mail_account）
// =============================================================================

function MailCreateDialog({
  open,
  onOpenChange,
  onCreated,
}: {
  open: boolean
  onOpenChange: (open: boolean) => void
  onCreated: () => void
}) {
  const [form, setForm] = useState({
    name: "",
    mailbox_type: "TempMail",
    base_url: "",
    username: "",
    mail_suffix: "",
    password: "",
    secret_key: "",
  })
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    if (open) {
      setForm({
        name: "",
        mailbox_type: "TempMail",
        base_url: "",
        username: "",
        mail_suffix: "",
        password: "",
        secret_key: "",
      })
    }
  }, [open])

  const create = async () => {
    if (!form.name.trim()) {
      toast.error("请填写邮箱名称")
      return
    }
    setSaving(true)
    try {
      // 先建实例（容器），再在其下建账户明细——账户配置在同一步一次填完。
      const inst = await createInstance({ tool_kind: "mail", name: form.name.trim() })
      await createMailAccount(inst.id, {
        display_name: form.name.trim(),
        mailbox_type: form.mailbox_type,
        base_url: form.base_url.trim() || undefined,
        username: form.username.trim() || undefined,
        mail_suffix: form.mail_suffix.trim() || undefined,
        password: form.password || undefined,
        secret_key: form.secret_key || undefined,
      })
      toast.success("已创建")
      onOpenChange(false)
      onCreated()
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "创建失败")
    } finally {
      setSaving(false)
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[85vh] max-w-lg overflow-y-auto">
        <DialogHeader>
          <DialogTitle>新建邮箱服务</DialogTitle>
          <DialogDescription>填入邮箱账户配置，创建后即可使用；转发别名可在创建后到「邮箱设置」里加。</DialogDescription>
        </DialogHeader>

        <div className="flex flex-col gap-3">
          <div className="grid grid-cols-2 gap-3">
            <div className="flex flex-col gap-1.5">
              <Label>名称</Label>
              <Input
                value={form.name}
                onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
                placeholder="我的邮箱"
              />
            </div>
            <div className="flex flex-col gap-1.5">
              <Label>类型</Label>
              <Select
                value={form.mailbox_type}
                onValueChange={(v) => setForm((f) => ({ ...f, mailbox_type: v }))}
              >
                <SelectTrigger>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {MAILBOX_TYPES.map((t) => (
                    <SelectItem key={t} value={t}>
                      {t}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>
          <div className="flex flex-col gap-1.5">
            <Label>服务器地址</Label>
            <Input
              value={form.base_url}
              onChange={(e) => setForm((f) => ({ ...f, base_url: e.target.value }))}
              placeholder="https://mail.example.com"
            />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label>用户名</Label>
            <Input
              value={form.username}
              onChange={(e) => setForm((f) => ({ ...f, username: e.target.value }))}
              placeholder="user@example.com"
            />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label>邮箱后缀</Label>
            <Input
              value={form.mail_suffix}
              onChange={(e) => setForm((f) => ({ ...f, mail_suffix: e.target.value }))}
              placeholder="example.com"
            />
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div className="flex flex-col gap-1.5">
              <Label>密码</Label>
              <Input
                type="password"
                value={form.password}
                onChange={(e) => setForm((f) => ({ ...f, password: e.target.value }))}
                placeholder="密码"
              />
            </div>
            <div className="flex flex-col gap-1.5">
              <Label>密钥</Label>
              <Input
                type="password"
                value={form.secret_key}
                onChange={(e) => setForm((f) => ({ ...f, secret_key: e.target.value }))}
                placeholder="可选"
              />
            </div>
          </div>
        </div>

        <DialogFooter>
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            取消
          </Button>
          <Button onClick={() => void create()} disabled={saving}>
            {saving && <Spinner className="mr-2 size-4" />}
            创建
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

// =============================================================================
// 外部 MCP 使用设置弹框（页面顶部，所有工具通用）
// =============================================================================
//
// 主视图（列表态）= 查看/管理「已有配置」：本类工具的 MCP 接入地址、工具方法，以及
// 所有已开放 token（含实例、权限、重置/停用/删除）。编辑态只承载「新增绑定」表单。

interface ExternalOpeningRow {
  token: BuiltinToolToken
  instance: BuiltinToolInstance
  permission: string
}

function ExternalOpeningDialog({ open, onOpenChange }: {
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const [kind, setKind] = useState<ToolKind>("cdp")
  const [mode, setMode] = useState<"list" | "edit">("list")
  const [instances, setInstances] = useState<BuiltinToolInstance[]>([])
  const [integration, setIntegration] = useState<BuiltinMcpIntegration | null>(null)
  const [rows, setRows] = useState<ExternalOpeningRow[]>([])
  const [loading, setLoading] = useState(false)
  const [configJson, setConfigJson] = useState<string | null>(null)

  // 编辑态（仅新增绑定）状态
  const [editInstanceId, setEditInstanceId] = useState("")
  const [editClients, setEditClients] = useState<Array<Record<string, unknown>>>([])
  const [targetClientId, setTargetClientId] = useState("")
  const [creating, setCreating] = useState(false)

  const permissionLabel = useCallback(
    (token: BuiltinToolToken, cdpClients: Array<Record<string, unknown>>): string => {
      if (kind === "mail") return "整个邮箱实例"
      if (!token.target_id) return "未绑定客户端"
      const client = cdpClients.find((c) => String(c.id) === String(token.target_id))
      return client ? String(client.name || `客户端 #${token.target_id}`) : `客户端 #${token.target_id}`
    },
    [kind],
  )

  // 列表态：拉本类工具所有实例的 external token，聚合成「实例 + 权限」行。
  const loadList = useCallback(async (nextKind: ToolKind) => {
    setLoading(true)
    try {
      const [instanceResp, metadata] = await Promise.all([
        listInstances(nextKind),
        getBuiltinMcpIntegration(nextKind),
      ])
      setInstances(instanceResp.instances)
      setIntegration(metadata)
      const perInstance = await Promise.all(
        instanceResp.instances.map(async (inst) => {
          const [tokenResp, detailResp] = await Promise.all([
            listExternalOpenings(inst.id),
            nextKind === "cdp" ? listDetails(inst.id, "cdp_client") : Promise.resolve({ details: [] }),
          ])
          return tokenResp.tokens
            .filter((t) => t.target_type === "external")
            .map((token) => ({ token, instance: inst, permission: permissionLabel(token, detailResp.details) }))
        }),
      )
      setRows(perInstance.flat())
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "加载外部 MCP 列表失败")
    } finally {
      setLoading(false)
    }
  }, [permissionLabel])

  useEffect(() => {
    if (open) { setMode("list"); void loadList(kind) }
  }, [open, kind, loadList])

  const showConfig = (plaintext: string) => {
    if (integration) setConfigJson(formatExternalMcpConfig(integration, plaintext))
  }

  // 编辑态：选实例后拉其 CDP 客户端（邮箱无需选客户端）。
  const enterEdit = (instanceId: string) => {
    setEditInstanceId(instanceId)
    setEditClients([]); setTargetClientId("")
    setMode("edit")
    if (instanceId && kind === "cdp") {
      void listDetails(Number(instanceId), "cdp_client").then(({ details }) => {
        setEditClients(details)
        const first = details.find((d) => d.detail_type === "cdp_client" && d.enabled !== false)
        setTargetClientId(first ? String(first.id) : "")
      }).catch((e) => toast.error(e instanceof Error ? e.message : "加载客户端失败"))
    }
  }
  const exitEdit = () => { setMode("list"); void loadList(kind) }

  const create = async () => {
    if (!editInstanceId || (kind === "cdp" && !targetClientId)) return
    setCreating(true)
    try {
      const result = await createExternalOpening(Number(editInstanceId), {
        target_id: kind === "cdp" ? targetClientId : null,
      })
      showConfig(result.plaintext)
      setMode("list")
      await loadList(kind)
    } catch (e) {
      toast.error(e instanceof Error ? e.message : "创建外部 MCP token 失败")
    } finally { setCreating(false) }
  }

  // 列表态针对已有配置的操作：重置 / 停用启用 / 删除，操作后刷新列表。
  const reset = async (token: BuiltinToolToken) => {
    try {
      const result = await rotateToken(token.id)
      showConfig(result.plaintext)
      await loadList(kind)
    } catch (e) { toast.error(e instanceof Error ? e.message : "重置 token 失败") }
  }
  const toggle = async (token: BuiltinToolToken) => {
    try {
      await setTokenStatus(token.id, token.status === "active" ? "disabled" : "active")
      await loadList(kind)
    } catch (e) { toast.error(e instanceof Error ? e.message : "更新状态失败") }
  }
  const remove = async (token: BuiltinToolToken) => {
    try {
      await deleteToken(token.id)
      await loadList(kind)
    } catch (e) { toast.error(e instanceof Error ? e.message : "删除失败") }
  }

  const editInstance = instances.find((i) => String(i.id) === editInstanceId)
  const editEnabledClients = editClients.filter((c) => c.enabled !== false)

  return <>
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex max-h-[92vh] w-[95vw] max-w-none flex-col overflow-hidden sm:max-w-6xl">
        <DialogHeader>
          <DialogTitle>外部 MCP 使用设置</DialogTitle>
          <DialogDescription>查看本工具的 MCP 接入地址与方法，管理对外开放的访问 token，并复制可直接使用的配置 JSON。</DialogDescription>
        </DialogHeader>
        <Tabs value={kind} onValueChange={(v) => { setKind(v as ToolKind); setMode("list") }}>
          <TabsList className="grid w-full grid-cols-2">
            <TabsTrigger value="cdp">浏览器（CDP）</TabsTrigger>
            <TabsTrigger value="mail">邮箱</TabsTrigger>
          </TabsList>
        </Tabs>

        <div className="min-h-0 flex-1 overflow-y-auto pr-1">
          {mode === "list" ? (
            <div className="flex flex-col gap-4">
              {/* MCP 接入地址（针对整个工具类型的配置，常驻可见） */}
              {integration && <div className="space-y-2 rounded-md border p-3">
                <div className="flex items-center gap-2"><Badge variant="outline">{integration.transport.toUpperCase()}</Badge><span className="font-medium">{integration.display_name}</span><Badge variant={integration.enabled ? "default" : "secondary"}>{integration.enabled ? "已启用" : "未启用"}</Badge></div>
                <div className="flex items-center gap-2"><span className="shrink-0 text-xs text-muted-foreground">MCP 地址</span><code className="min-w-0 flex-1 overflow-x-auto rounded bg-muted px-2 py-1 text-xs">{integration.sse_url}</code><Button variant="ghost" size="icon-sm" onClick={() => void copyText(integration.sse_url)}><Copy className="size-4" /></Button></div>
                <p className="text-xs text-muted-foreground">外部平台以 MCP over SSE 接入，token 作为 <code>?token=</code> 或 <code>Authorization: Bearer</code> 传入。CDP 扩展 WebSocket 是另一条连接链路，不用于此配置。</p>
              </div>}

              {/* 工具与方法（配置说明，常驻可见） */}
              <Accordion type="multiple" className="rounded-md border px-3">
                <AccordionItem value="tools"><AccordionTrigger>MCP 工具与方法（{integration?.tools.length || 0}）</AccordionTrigger><AccordionContent className="space-y-2">
                  {(integration?.tools || []).map((tool) => <div key={tool.name} className="rounded border p-2"><code className="text-xs font-semibold">{tool.name}</code><p className="mt-1 text-xs text-muted-foreground">{tool.description}</p><pre className="mt-2 max-h-44 overflow-auto whitespace-pre-wrap rounded bg-muted p-2 text-[11px]">{JSON.stringify(tool.inputSchema, null, 2)}</pre></div>)}
                  {!integration?.tools.length && <p className="text-sm text-muted-foreground">Runtime 尚未加载，暂时无法读取工具列表。</p>}
                </AccordionContent></AccordionItem>
                {integration?.resources.length ? <AccordionItem value="resources"><AccordionTrigger>关联资源</AccordionTrigger><AccordionContent className="space-y-1">
                  {integration.resources.map((r) => <div key={r.name} className="text-xs text-muted-foreground">{r.title} · {r.cardinality || "resource"}</div>)}
                </AccordionContent></AccordionItem> : null}
              </Accordion>

              {/* 已开放 token 列表 + 列表旁的「新建」 */}
              <div className="flex flex-col gap-3">
                <div className="flex items-center justify-between">
                  <div className="text-sm font-medium">已开放的外部 MCP token</div>
                  <Button size="sm" onClick={() => enterEdit(instances[0] ? String(instances[0].id) : "")} disabled={!instances.length}>
                    <Plus className="mr-1 size-4" />新建
                  </Button>
                </div>
                {loading ? (
                  <div className="flex justify-center py-8"><Spinner className="size-5" /></div>
                ) : !instances.length ? (
                  <p className="py-6 text-center text-sm text-muted-foreground">
                    还没有{kind === "cdp" ? "浏览器" : "邮箱"}实例，请先在上方创建。
                  </p>
                ) : (
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>实例</TableHead>
                        <TableHead>权限</TableHead>
                        <TableHead className="w-[150px]">Token 提示</TableHead>
                        <TableHead className="w-[80px]">状态</TableHead>
                        <TableHead className="w-[220px] text-right">操作</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {!rows.length ? (
                        <TableRow><TableCell colSpan={5} className="h-20 text-center text-muted-foreground">暂无外部 MCP token，点右上角「新建」</TableCell></TableRow>
                      ) : rows.map(({ token, instance, permission }) => (
                        <TableRow key={token.id}>
                          <TableCell><div className="font-medium">{instance.name}</div><div className="text-xs text-muted-foreground">#{instance.id}</div></TableCell>
                          <TableCell className="text-sm">{permission}</TableCell>
                          <TableCell><code className="text-xs text-muted-foreground">{token.token_hint || "—"}</code></TableCell>
                          <TableCell><Badge variant={token.status === "active" ? "secondary" : "outline"}>{token.status === "active" ? "启用" : "停用"}</Badge></TableCell>
                          <TableCell className="text-right">
                            <div className="flex justify-end gap-1">
                              <Button variant="ghost" size="sm" onClick={() => void reset(token)}>重置</Button>
                              <Button variant="ghost" size="sm" onClick={() => void toggle(token)}>{token.status === "active" ? "停用" : "启用"}</Button>
                              <Button variant="ghost" size="icon-sm" onClick={() => void remove(token)}><Trash2 className="size-4" /></Button>
                            </div>
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
              </div>
            </div>
          ) : (
            // 编辑态：只放「新增绑定」表单。
            <div className="flex flex-col gap-4">
              <div className="flex items-center gap-2">
                <Button variant="ghost" size="sm" onClick={exitEdit}><ArrowLeft className="mr-1 size-4" />返回列表</Button>
                <span className="text-sm font-medium">新建外部 MCP token</span>
              </div>
              <div className="space-y-1.5"><Label>工具实例</Label><Select value={editInstanceId} onValueChange={(v) => enterEdit(v)}>
                <SelectTrigger><SelectValue placeholder="选择实例" /></SelectTrigger>
                <SelectContent>{instances.map((item) => <SelectItem key={item.id} value={String(item.id)}>{item.name}</SelectItem>)}</SelectContent>
              </Select></div>
              {kind === "cdp" && <div className="space-y-1.5"><Label>允许操作的浏览器客户端</Label><Select value={targetClientId} onValueChange={setTargetClientId}>
                <SelectTrigger><SelectValue placeholder="选择已启用客户端" /></SelectTrigger>
                <SelectContent>{editEnabledClients.map((c) => <SelectItem key={String(c.id)} value={String(c.id)}>{String(c.name || `客户端 #${c.id}`)}</SelectItem>)}</SelectContent>
              </Select>{!editEnabledClients.length && <p className="text-xs text-muted-foreground">该实例还没有已启用的客户端，请先在浏览器实例下创建。</p>}</div>}
              {kind === "mail" && <p className="text-xs text-muted-foreground">邮箱外部 token 绑定{editInstance ? `「${editInstance.name}」` : "整个"}实例，可访问该实例配置的账户与转发别名。</p>}
              <div>
                <Button onClick={() => void create()} disabled={creating || !editInstanceId || (kind === "cdp" && !targetClientId)}>
                  {creating ? <Spinner className="mr-2 size-4" /> : <Share2 className="mr-2 size-4" />}创建外部 MCP token
                </Button>
              </div>
            </div>
          )}
        </div>

        <DialogFooter><Button variant="outline" onClick={() => onOpenChange(false)}>关闭</Button></DialogFooter>
      </DialogContent>
    </Dialog>
    <Dialog open={configJson !== null} onOpenChange={(next) => !next && setConfigJson(null)}>
      <DialogContent className="max-w-2xl"><DialogHeader><DialogTitle>一次性外部 MCP 配置</DialogTitle><DialogDescription>配置已写入本次新 token。关闭后无法再次查看完整 token。</DialogDescription></DialogHeader><Textarea value={configJson || ""} onChange={(e) => setConfigJson(e.target.value)} className="min-h-72 font-mono text-xs" /><DialogFooter><Button variant="outline" onClick={() => void copyText(configJson || "")}><Copy className="mr-2 size-4" />复制 JSON</Button><Button onClick={() => setConfigJson(null)}>完成</Button></DialogFooter></DialogContent>
    </Dialog>
  </>
}
