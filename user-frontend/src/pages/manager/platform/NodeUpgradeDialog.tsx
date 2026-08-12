import { useEffect, useMemo, useState } from "react"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { Label } from "@/components/ui/label"
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select"
import { toast } from "sonner"
import { fetchMarketManifest, type MarketItem, type MarketManifest } from "@/api/marketplaceRaw"
import {
  getNodeUpgradeDefaults,
  runtimeUpgradeNode,
  selfUpgradeNode,
  type NodeInfo,
} from "@/@admin-port/api/nodes"
import { getProxies, type ProxyEntry } from "@/@admin-port/api/proxyPool"

export type UpgradeKind = "node" | "runtime"

const DIRECT = "__direct__"

type Asset = {
  filename?: string
  role?: string
  platform?: string
  arch?: string
  format?: string
  download_url?: string
  digest?: string
  size_bytes?: number
}

function assetRoleFor(kind: UpgradeKind, node: NodeInfo): string {
  if (kind === "runtime") return "runtime"
  const role = (node.role || "").trim()
  return role === "management" ? "management" : "execution"
}

/**
 * 节点升级弹窗：选市场版本 + 本次下载代理。
 *
 * 下发时只提交 version_id / proxy_config_id，下载地址由服务端解析并探测，
 * 浏览器不提交任意 URL。node 模式代理（经其他节点隧道）对节点自身下载无意义，
 * 这里直接过滤掉。
 */
export function NodeUpgradeDialog({
  open,
  onOpenChange,
  node,
  kind,
  versions,
  onDone,
}: {
  open: boolean
  onOpenChange: (v: boolean) => void
  node: NodeInfo | null
  kind: UpgradeKind
  versions: MarketItem[]
  onDone: (message: string) => void
}) {
  const [versionId, setVersionId] = useState("")
  const [proxyId, setProxyId] = useState(DIRECT)
  const [proxies, setProxies] = useState<ProxyEntry[]>([])
  const [manifest, setManifest] = useState<MarketManifest | null>(null)
  const [submitting, setSubmitting] = useState(false)

  // 默认选最新的正式版；测试版需要手动选。
  const candidates = useMemo(
    () => versions.filter((item) => item.status !== "draft"),
    [versions],
  )

  useEffect(() => {
    if (!open) return
    setManifest(null)
    setVersionId(candidates.find((item) => !item.test_version)?.id || candidates[0]?.id || "")
    void getProxies()
      .then((list) => setProxies(list.filter((entry) => entry.mode !== "node")))
      .catch(() => setProxies([]))
    void getNodeUpgradeDefaults()
      .then((defaults) => setProxyId(defaults.last_proxy_id || DIRECT))
      .catch(() => setProxyId(DIRECT))
  }, [open, candidates])

  useEffect(() => {
    if (!versionId) {
      setManifest(null)
      return
    }
    let cancelled = false
    void fetchMarketManifest("node-versions", versionId)
      .then((data) => { if (!cancelled) setManifest(data) })
      .catch(() => { if (!cancelled) setManifest(null) })
    return () => { cancelled = true }
  }, [versionId])

  const asset: Asset | null = useMemo(() => {
    if (!manifest || !node) return null
    const assets = (manifest as unknown as { assets?: Asset[] }).assets || []
    const wantedRole = assetRoleFor(kind, node)
    const os = node.capabilities?.os
    const arch = node.capabilities?.arch
    return assets.find((a) => a.role === wantedRole && a.platform === os && a.arch === arch) || null
  }, [manifest, node, kind])

  const submit = async () => {
    if (!node || !versionId) return
    setSubmitting(true)
    try {
      const options = { versionId, proxyConfigId: proxyId === DIRECT ? "" : proxyId }
      if (kind === "node") await selfUpgradeNode(node.node_id, options)
      else await runtimeUpgradeNode(node.node_id, options)
      onDone(
        kind === "node"
          ? "升级已接受，等待节点重连并上报新的节点程序版本"
          : "Runtime 已下发，等待节点上报新的 Runtime 版本",
      )
      onOpenChange(false)
    } catch (error) {
      toast.error("升级请求失败", { description: error instanceof Error ? error.message : String(error) })
    } finally {
      setSubmitting(false)
    }
  }

  const title = kind === "node" ? "升级节点程序" : "升级 agent-compose Runtime"

  return <Dialog open={open} onOpenChange={onOpenChange}>
    <DialogContent className="max-w-lg">
      <DialogHeader>
        <DialogTitle>{title}</DialogTitle>
        <p className="text-xs text-muted-foreground">
          节点直接从 GitHub 下载发行资产；服务端会先按所选代理探测可达性，探测失败不会下发。
        </p>
      </DialogHeader>
      <div className="space-y-4">
        <div className="space-y-1.5">
          <Label>目标版本</Label>
          <Select value={versionId} onValueChange={setVersionId}>
            <SelectTrigger><SelectValue placeholder="选择市场版本" /></SelectTrigger>
            <SelectContent>
              {candidates.map((item) => (
                <SelectItem key={item.id} value={item.id}>
                  v{item.latest_version || "-"}{item.test_version ? "（测试版）" : ""}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          {candidates.length === 0 && <p className="text-xs text-destructive">市场暂无已发布的节点版本</p>}
        </div>

        <div className="space-y-1.5">
          <Label>下载代理</Label>
          <Select value={proxyId} onValueChange={setProxyId}>
            <SelectTrigger><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value={DIRECT}>直连（不使用代理）</SelectItem>
              {proxies.map((entry) => (
                <SelectItem key={entry.id} value={entry.id}>{entry.name || entry.id}（{entry.mode}）</SelectItem>
              ))}
            </SelectContent>
          </Select>
          <p className="text-xs text-muted-foreground">默认预选上次升级用过的代理，可改。支持 http/https/socks5 与 URL 前缀（CF）。</p>
        </div>

        <div className="rounded-lg border bg-muted/40 p-3 text-xs space-y-1">
          {asset ? (
            <>
              <div className="font-mono break-all">{asset.filename}</div>
              <div className="text-muted-foreground break-all">{asset.download_url}</div>
              <div className="text-muted-foreground font-mono">{asset.digest}</div>
            </>
          ) : versionId ? (
            <span className="text-destructive">
              该版本不含本节点（{node?.capabilities?.os || "?"}/{node?.capabilities?.arch || "?"}
              {kind === "node" ? ` · ${assetRoleFor(kind, node || ({} as NodeInfo))}` : ""}）所需资产
            </span>
          ) : (
            <span className="text-muted-foreground">选择版本后显示将下发的下载地址与校验和</span>
          )}
        </div>

        <div className="flex justify-end gap-2 border-t pt-4">
          <Button variant="outline" onClick={() => onOpenChange(false)}>取消</Button>
          <Button disabled={submitting || !versionId || !asset} onClick={() => void submit()}>
            {submitting ? "下发中..." : "下发升级"}
          </Button>
        </div>
      </div>
    </DialogContent>
  </Dialog>
}
