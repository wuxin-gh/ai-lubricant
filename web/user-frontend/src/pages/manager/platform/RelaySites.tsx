/**
 * 中转站点管理页。
 * 从 admin-frontend 的 antd 版（pages/RelaySites/RelaySites.tsx）重写为 shadcn。
 * 数据层复用 @admin/api（纯 axios）；view 层用 @/components 与 platform-page 壳。
 */
import { useCallback, useEffect, useState } from "react"
import { RefreshCw } from "lucide-react"
import { AdminPage, SectionCard, StatGrid, StatCard } from "@/components/manager/platform-page"
import { Button } from "@/components/ui/button"
import { Badge } from "@/components/ui/badge"
import { Alert, AlertDescription, AlertAction } from "@/components/ui/alert"
import { Spinner } from "@/components/ui/spinner"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { getRelaySites } from "@admin/api/relaySites"
import type { RelaySite } from "@admin/types/admin"

function formatTime(ts: number | undefined): string {
  if (!ts) return "—"
  const value = ts > 1_000_000_000_000 ? ts : ts * 1000
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return "—"
  return date.toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  })
}

function formatBalance(lastBalance: Record<string, unknown> | undefined): string {
  if (!lastBalance) return "—"
  if (!lastBalance.ok) return "获取失败"
  const data = lastBalance.data as Record<string, unknown> | undefined
  if (!data) return "—"
  const balance = data.balance
  if (typeof balance === "number") return balance.toFixed(2)
  if (typeof balance === "string") return balance
  return "—"
}

export function RelaySites() {
  const [sites, setSites] = useState<RelaySite[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const loadSites = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const data = await getRelaySites()
      setSites(data)
    } catch (err) {
      setError(err instanceof Error ? err.message : "获取中转站列表失败")
      setSites([])
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadSites()
  }, [loadSites])

  const totalSites = sites.length
  const enabledSites = sites.filter((site) => site.enabled).length
  const totalAccounts = sites.reduce((sum, site) => sum + (site.accounts?.length ?? 0), 0)
  const totalApiKeys = sites.reduce((sum, site) => sum + (site.api_keys?.length ?? 0), 0)

  const showError = error && sites.length === 0

  return (
    <AdminPage
      title="中转站点"
      description="管理分布式中转节点和代理服务器"
      actions={
        <Button variant="outline" disabled={loading} onClick={() => void loadSites()}>
          {loading ? <Spinner /> : <RefreshCw />}
          刷新
        </Button>
      }
    >
      <StatGrid columns={4}>
        <StatCard label="站点总数" value={totalSites} tone="blue" />
        <StatCard label="启用站点" value={enabledSites} tone="green" />
        <StatCard label="账号总数" value={totalAccounts} />
        <StatCard label="API Key 总数" value={totalApiKeys} tone="yellow" />
      </StatGrid>

      <SectionCard
        title="站点列表"
        extra={<span className="text-sm text-muted-foreground">共 {totalSites} 个站点</span>}
      >
        {showError ? (
          <Alert variant="destructive">
            <AlertDescription>{error}</AlertDescription>
            <AlertAction>
              <Button size="sm" variant="outline" onClick={() => void loadSites()}>
                重试
              </Button>
            </AlertAction>
          </Alert>
        ) : (
          <div className="relative overflow-x-auto">
            {loading ? (
              <div className="flex items-center justify-center py-12 text-muted-foreground">
                <Spinner className="size-6" />
              </div>
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead style={{ width: 80 }}>ID</TableHead>
                    <TableHead style={{ width: 220 }}>站点名称</TableHead>
                    <TableHead>Base URL</TableHead>
                    <TableHead style={{ width: 100 }}>余额</TableHead>
                    <TableHead style={{ width: 80 }}>状态</TableHead>
                    <TableHead style={{ width: 80 }}>账号</TableHead>
                    <TableHead style={{ width: 90 }}>API Key</TableHead>
                    <TableHead style={{ width: 170 }}>创建时间</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {sites.length === 0 ? (
                    <TableRow>
                      <TableCell colSpan={8} className="h-24 text-center text-muted-foreground">
                        暂无中转站数据
                      </TableCell>
                    </TableRow>
                  ) : (
                    sites.map((row) => (
                      <TableRow key={row.id}>
                        <TableCell>{row.id}</TableCell>
                        <TableCell>
                          <div className="flex flex-col gap-1">
                            <span className="font-medium">{row.name}</span>
                            <span className="text-xs text-muted-foreground">{row.framework || "—"}</span>
                          </div>
                        </TableCell>
                        <TableCell>
                          <code className="rounded bg-muted px-1 py-0.5 text-xs">{row.base_url}</code>
                        </TableCell>
                        <TableCell>{formatBalance(row.last_balance)}</TableCell>
                        <TableCell>
                          <Badge variant={row.enabled ? "secondary" : "destructive"}>
                            {row.enabled ? "启用" : "禁用"}
                          </Badge>
                        </TableCell>
                        <TableCell>{String(row.accounts?.length ?? 0)}</TableCell>
                        <TableCell>{String(row.api_keys?.length ?? 0)}</TableCell>
                        <TableCell>{formatTime(row.created_at)}</TableCell>
                      </TableRow>
                    ))
                  )}
                </TableBody>
              </Table>
            )}
          </div>
        )}
      </SectionCard>
    </AdminPage>
  )
}
