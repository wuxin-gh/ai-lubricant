/**
 * 代理池管理页 —— 从 admin-frontend 的 antd 版重写为 shadcn。
 * 数据层沿用 `@admin/api/proxyPool`（纯 axios），仅重写 view 层。
 */
import { useEffect, useMemo, useState } from "react"
import { Plus, RefreshCw, Eye, EyeOff } from "lucide-react"
import {
  AdminPage,
  SectionCard,
  StatGrid,
  StatCard,
  InfoList,
  SimpleTable,
} from "@/components/manager/platform-page"
import type { SimpleTableColumn } from "@/components/manager/platform-page"
import { Alert, AlertTitle, AlertDescription, AlertAction } from "@/components/ui/alert"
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
  addProxy,
  deleteProxy,
  getProxies,
  updateProxies,
} from "@admin/api/proxyPool"
import type { ProxyEntry, ProxyInput } from "@admin/api/proxyPool"

interface ProxyFormValues {
  name: string
  url: string
  username?: string
  password?: string
}

interface ProxyRow extends Record<string, unknown> {
  id: string
  name: string
  url: string
  protocol: string
  auth: boolean
}

function extractProtocol(url: string): string {
  const match = url.match(/^([a-z]+):\/\//i)
  return match ? match[1].toUpperCase() : "HTTP"
}

const EMPTY_FORM: ProxyFormValues = { name: "", url: "", username: "", password: "" }

export function ProxyPool() {
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [proxies, setProxies] = useState<ProxyEntry[]>([])
  const [deleteLoadingId, setDeleteLoadingId] = useState<string | null>(null)

  const [modalOpen, setModalOpen] = useState(false)
  const [editingProxy, setEditingProxy] = useState<ProxyEntry | null>(null)
  const [saving, setSaving] = useState(false)
  const [modalError, setModalError] = useState<string | null>(null)

  const [form, setForm] = useState<ProxyFormValues>(EMPTY_FORM)
  const [nameError, setNameError] = useState<string | null>(null)
  const [urlError, setUrlError] = useState<string | null>(null)
  const [showPassword, setShowPassword] = useState(false)

  // 删除确认框状态
  const [confirmRow, setConfirmRow] = useState<ProxyRow | null>(null)

  const isEdit = !!editingProxy

  const fetchData = async () => {
    setLoading(true)
    setError(null)
    try {
      const data = await getProxies()
      setProxies(data)
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载数据失败")
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    void fetchData()
  }, [])

  const openAddModal = () => {
    setEditingProxy(null)
    setModalError(null)
    setNameError(null)
    setUrlError(null)
    setShowPassword(false)
    setForm(EMPTY_FORM)
    setModalOpen(true)
  }

  const openEditModal = (proxy: ProxyEntry) => {
    setEditingProxy(proxy)
    setModalError(null)
    setNameError(null)
    setUrlError(null)
    setShowPassword(false)
    setForm({
      name: proxy.name,
      url: proxy.url,
      username: proxy.username,
      password: proxy.password,
    })
    setModalOpen(true)
  }

  const closeModal = () => {
    if (saving) return
    setModalOpen(false)
    setEditingProxy(null)
    setModalError(null)
  }

  const handleSubmit = async () => {
    setModalError(null)
    // 手动校验（对齐 antd Form 的 required 规则）
    let ok = true
    if (!form.name.trim()) {
      setNameError("请输入名称")
      ok = false
    } else {
      setNameError(null)
    }
    if (!form.url.trim()) {
      setUrlError("请输入 URL")
      ok = false
    } else {
      setUrlError(null)
    }
    if (!ok) return

    const payload: ProxyInput = {
      name: form.name.trim(),
      url: form.url.trim(),
      username: (form.username || "").trim(),
      password: form.password || "",
    }

    setSaving(true)
    try {
      if (editingProxy) {
        const current = await getProxies()
        await updateProxies(
          current.map((proxy) =>
            proxy.id === editingProxy.id
              ? payload
              : {
                  name: proxy.name,
                  url: proxy.url,
                  username: proxy.username,
                  password: proxy.password,
                },
          ),
        )
        toast.success("代理已更新")
      } else {
        await addProxy(payload)
        toast.success("代理已添加")
      }
      await fetchData()
      setModalOpen(false)
      setEditingProxy(null)
    } catch (err) {
      const action = isEdit ? "保存" : "添加"
      setModalError(
        err instanceof Error ? `${action}代理失败: ${err.message}` : `${action}代理失败`,
      )
    } finally {
      setSaving(false)
    }
  }

  const handleDelete = async (row: ProxyRow) => {
    setDeleteLoadingId(row.id)
    try {
      await deleteProxy(row.id)
      toast.success("代理已删除")
      await fetchData()
    } catch (err) {
      toast.error(err instanceof Error ? `删除代理失败: ${err.message}` : "删除代理失败")
    } finally {
      setDeleteLoadingId(null)
    }
  }

  const rows: ProxyRow[] = useMemo(
    () =>
      proxies.map((p) => ({
        id: p.id,
        name: p.name,
        url: p.url,
        protocol: extractProtocol(p.url),
        auth: !!p.username,
      })),
    [proxies],
  )

  const authCount = rows.filter((r) => r.auth).length
  const noAuthCount = rows.length - authCount

  const columns: SimpleTableColumn<ProxyRow>[] = [
    { key: "name", label: "名称", width: 180 },
    {
      key: "url",
      label: "端点",
      width: 360,
      render: (_v, row) => (
        <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs">{row.url}</code>
      ),
    },
    {
      key: "protocol",
      label: "协议",
      width: 90,
      render: (_v, row) => (
        <Badge variant="outline" className="text-blue-600 dark:text-blue-400">
          {row.protocol}
        </Badge>
      ),
    },
    {
      key: "auth",
      label: "认证",
      width: 110,
      render: (_v, row) =>
        row.auth ? (
          <Badge variant="outline" className="text-green-600 dark:text-green-400">
            已配置
          </Badge>
        ) : (
          <Badge variant="secondary">无认证</Badge>
        ),
    },
    {
      key: "id",
      label: "ID",
      width: 200,
      render: (_v, row) => <span className="text-muted-foreground">{row.id}</span>,
    },
    {
      key: "actions",
      label: "操作",
      width: 160,
      render: (_v, row) => (
        <div className="flex gap-2">
          <Button
            size="sm"
            variant="outline"
            onClick={() => openEditModal(proxies.find((p) => p.id === row.id)!)}
          >
            编辑
          </Button>
          <Button
            size="sm"
            variant="destructive"
            disabled={deleteLoadingId === row.id}
            onClick={() => setConfirmRow(row)}
          >
            删除
          </Button>
        </div>
      ),
    },
  ]

  return (
    <AdminPage
      title="代理池"
      description="管理账号访问上游时的代理服务器"
      actions={
        <>
          <Button variant="outline" disabled={loading} onClick={() => void fetchData()}>
            <RefreshCw className={loading ? "animate-spin" : undefined} />
            刷新数据
          </Button>
          <Button onClick={openAddModal}>
            <Plus />
            添加代理
          </Button>
        </>
      }
    >
      {error ? (
        <Alert variant="destructive">
          <AlertTitle>加载失败</AlertTitle>
          <AlertDescription>{error}</AlertDescription>
          <AlertAction>
            <Button size="sm" variant="outline" onClick={() => void fetchData()}>
              重试
            </Button>
          </AlertAction>
        </Alert>
      ) : null}

      <StatGrid columns={3}>
        <StatCard label="代理总数" value={rows.length} tone="blue" />
        <StatCard label="需认证" value={authCount} tone="green" />
        <StatCard label="无认证" value={noAuthCount} tone="yellow" />
      </StatGrid>

      <SectionCard
        title="代理列表"
        extra={<span className="text-sm text-muted-foreground">共 {rows.length} 个代理</span>}
      >
        {loading ? (
          <div className="flex h-24 items-center justify-center">
            <Spinner />
          </div>
        ) : (
          <SimpleTable<ProxyRow>
            rowKey="id"
            columns={columns}
            rows={rows}
            emptyText="暂无代理配置"
          />
        )}
      </SectionCard>

      <SectionCard
        title="配置说明"
        extra={<span className="text-sm text-muted-foreground">代理与账号的关联方式</span>}
      >
        <InfoList
          columns={1}
          items={[
            { label: "代理来源", value: "config.json → proxies" },
            { label: "账号绑定", value: "在账号配置中选择代理池中的代理" },
            { label: "认证方式", value: "用户名/密码自动拼入代理 URL" },
            { label: "协议支持", value: "HTTP / SOCKS5（由 URL scheme 决定）" },
          ]}
        />
      </SectionCard>

      <Dialog open={modalOpen} onOpenChange={(o) => (o ? undefined : closeModal())}>
        <DialogContent className="sm:max-w-[640px]">
          <DialogHeader>
            <DialogTitle>{isEdit ? "编辑代理" : "添加代理"}</DialogTitle>
          </DialogHeader>

          <div className="flex flex-col gap-4">
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="proxy-name">名称</Label>
              <Input
                id="proxy-name"
                autoFocus
                disabled={saving}
                placeholder="如：本地代理1"
                value={form.name}
                aria-invalid={!!nameError}
                onChange={(e) => setForm((f) => ({ ...f, name: e.target.value }))}
              />
              {nameError ? <span className="text-xs text-destructive">{nameError}</span> : null}
            </div>

            <div className="flex flex-col gap-1.5">
              <Label htmlFor="proxy-url">URL</Label>
              <Input
                id="proxy-url"
                disabled={saving}
                placeholder="http://127.0.0.1:7890"
                value={form.url}
                aria-invalid={!!urlError}
                onChange={(e) => setForm((f) => ({ ...f, url: e.target.value }))}
              />
              {urlError ? <span className="text-xs text-destructive">{urlError}</span> : null}
            </div>

            <div className="flex flex-col gap-1.5">
              <Label htmlFor="proxy-username">用户名</Label>
              <Input
                id="proxy-username"
                disabled={saving}
                autoComplete="off"
                placeholder="代理认证用户名（可选）"
                value={form.username ?? ""}
                onChange={(e) => setForm((f) => ({ ...f, username: e.target.value }))}
              />
            </div>

            <div className="flex flex-col gap-1.5">
              <Label htmlFor="proxy-password">密码</Label>
              <div className="relative">
                <Input
                  id="proxy-password"
                  type={showPassword ? "text" : "password"}
                  disabled={saving}
                  autoComplete="new-password"
                  placeholder="代理认证密码（可选）"
                  className="pr-9"
                  value={form.password ?? ""}
                  onChange={(e) => setForm((f) => ({ ...f, password: e.target.value }))}
                />
                <button
                  type="button"
                  tabIndex={-1}
                  className="absolute top-1/2 right-2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
                  onClick={() => setShowPassword((v) => !v)}
                  aria-label={showPassword ? "隐藏密码" : "显示密码"}
                >
                  {showPassword ? <EyeOff className="size-4" /> : <Eye className="size-4" />}
                </button>
              </div>
            </div>

            {!isEdit ? (
              <p className="mb-0 text-xs text-muted-foreground">
                用户名/密码会在运行时自动拼入代理 URL；账号只能从代理池绑定代理。
              </p>
            ) : null}

            {modalError ? (
              <Alert variant="destructive">
                <AlertDescription>{modalError}</AlertDescription>
              </Alert>
            ) : null}
          </div>

          <DialogFooter>
            <Button variant="outline" disabled={saving} onClick={closeModal}>
              取消
            </Button>
            <Button disabled={saving} onClick={() => void handleSubmit()}>
              {saving ? <Spinner /> : null}
              {isEdit ? "保存" : "添加代理"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AlertDialog
        open={confirmRow !== null}
        onOpenChange={(o) => (o ? undefined : setConfirmRow(null))}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {confirmRow ? `确定删除代理 ${confirmRow.name}？` : "确定删除代理？"}
            </AlertDialogTitle>
            <AlertDialogDescription>删除后无法恢复。</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>取消</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              disabled={confirmRow ? deleteLoadingId === confirmRow.id : false}
              onClick={() => {
                if (confirmRow) void handleDelete(confirmRow)
              }}
            >
              删除
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </AdminPage>
  )
}

export default ProxyPool
