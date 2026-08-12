import { useCallback, useEffect, useState, type ReactNode } from "react"
import { RefreshCw, Save } from "lucide-react"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { NativeSelect, NativeSelectOption } from "@/components/ui/native-select"
import { Spinner } from "@/components/ui/spinner"
import { Switch } from "@/components/ui/switch"
import { Textarea } from "@/components/ui/textarea"
import { fetchMarketIndex, fetchMarketManifest } from "@/api/marketplaceRaw"
import {
  getMarketplaceSourceConfig,
  getProxyPoolTabConfig,
  updateMarketplaceSourceConfig,
  type MarketplaceSourceConfig,
} from "@/@admin-port/api/globalConfig"
import type { ProxyEntry } from "@/@admin-port/api/proxyPool"
import { toast } from "sonner"

/**
 * 资源中心「配置」Tab：市场仓库源配置 + 版本与更新信息 + 渠道目录自动同步。
 *
 * 市场仓库、节点程序版本、渠道目录同步共用同一个 GitHub 市场仓库，所以只有这一份
 * 源配置（存 DB 主配置，改完热更新）。token 只显示「是否已配」，不回显明文。
 * 版本/更新日期/版本说明来自市场 raw（GitHub 下载），不是本地库。
 */

function FormField({ label, hint, children }: { label: string; hint?: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-1.5">
      <Label>{label}</Label>
      {hint ? <p className="text-xs leading-4 text-muted-foreground">{hint}</p> : null}
      {children}
    </div>
  )
}

export function ResourceConfigurationPanel() {
  const [config, setConfig] = useState<MarketplaceSourceConfig | null>(null)
  const [proxies, setProxies] = useState<ProxyEntry[]>([])
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const [repoUrl, setRepoUrl] = useState("")
  const [githubBranch, setGithubBranch] = useState("")
  const [modules, setModules] = useState("")
  const [indexName, setIndexName] = useState("")
  const [proxyId, setProxyId] = useState("")
  const [tokenInput, setTokenInput] = useState("")
  const [autoSync, setAutoSync] = useState(true)
  const [syncInterval, setSyncInterval] = useState(10)

  // 只读版本信息（市场 raw）。
  const [nodeVersion, setNodeVersion] = useState<{ version?: string; updated_at?: string; notes?: string } | null>(null)
  const [channelCount, setChannelCount] = useState<number | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const [source, proxyResp] = await Promise.all([
        getMarketplaceSourceConfig(),
        getProxyPoolTabConfig().catch(() => ({ proxies: [] as ProxyEntry[] })),
      ])
      setConfig(source)
      setProxies(proxyResp.proxies || [])
      setRepoUrl(source.repo_url)
      setGithubBranch(source.github_branch)
      setModules(source.modules)
      setIndexName(source.index_name)
      setProxyId(source.proxy_id)
      setAutoSync(source.auto_sync_enabled)
      setSyncInterval(source.sync_interval_minutes)
      setTokenInput("")

      // 版本/更新信息：直读市场 raw（与市场展示同源）。
      const nodeIdx = await fetchMarketIndex("node-versions", true).catch(() => [])
      const latest = nodeIdx[0]
      if (latest?.id) {
        const manifest = await fetchMarketManifest("node-versions", latest.id, true).catch(() => null)
        const extra = (manifest || {}) as Record<string, unknown>
        setNodeVersion({
          version: String(manifest?.version || latest.latest_version || ""),
          updated_at: String(extra.updated_at || ""),
          notes: String(extra.version_notes || extra.release_notes || ""),
        })
      } else {
        setNodeVersion(null)
      }
      const channelsIdx = await fetchMarketIndex("channels", true).catch(() => [])
      setChannelCount(channelsIdx.length)
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载市场源配置失败")
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { void load() }, [load])

  const save = async () => {
    setSaving(true)
    setError(null)
    try {
      await updateMarketplaceSourceConfig({
        repo_url: repoUrl.trim(),
        github_branch: githubBranch.trim(),
        modules: modules.trim(),
        index_name: indexName.trim(),
        proxy_id: proxyId,
        auto_sync_enabled: autoSync,
        sync_interval_minutes: syncInterval,
        // 留空=不改原 token；填了才下发。
        ...(tokenInput.trim() ? { github_token: tokenInput.trim() } : {}),
      })
      toast.success("市场源配置已保存并即时生效")
      await load()
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存失败")
    } finally {
      setSaving(false)
    }
  }

  if (loading) {
    return <div className="flex justify-center py-12"><Spinner className="size-6" /></div>
  }

  const effective = config?.effective

  return (
    <div className="space-y-4">
      <Alert>
        <AlertDescription>
          市场仓库、节点程序版本、渠道目录同步共用同一个 GitHub 市场仓库。这份配置同时决定：市场展示读哪个仓库、
          渠道目录从哪个仓库同步、节点程序从哪个仓库下载。保存后立即生效，无需重启。
        </AlertDescription>
      </Alert>

      <Card className="shadow-none">
        <CardHeader className="pb-3"><CardTitle className="text-base">仓库源</CardTitle></CardHeader>
        <CardContent className="space-y-4">
          <FormField label="仓库地址" hint={`留空则使用内置默认：${config?.default_repo_url || ""}`}>
            <Input value={repoUrl} onChange={(e) => setRepoUrl(e.target.value)} placeholder={config?.default_repo_url} />
          </FormField>
          <div className="grid gap-4 md:grid-cols-2">
            <FormField label="分支">
              <Input value={githubBranch} onChange={(e) => setGithubBranch(e.target.value)} placeholder="main" />
            </FormField>
            <FormField label="市场拉取代理" hint="raw / release 下载走这个代理；留空直连 GitHub。">
              <NativeSelect value={proxyId} onChange={(e) => setProxyId(e.target.value)}>
                <NativeSelectOption value="">不使用代理，直接连接 GitHub</NativeSelectOption>
                {proxies.map((proxy) => (
                  <NativeSelectOption key={proxy.id} value={proxy.id}>
                    {proxy.name}（{proxy.mode === "direct" ? "直连" : proxy.url || proxy.mode}）
                  </NativeSelectOption>
                ))}
              </NativeSelect>
            </FormField>
          </div>
          <div className="grid gap-4 md:grid-cols-2">
            <FormField label="模块列表" hint="逗号分隔，决定仓库暴露哪些模块。">
              <Input value={modules} onChange={(e) => setModules(e.target.value)} placeholder="mcp,plugins,skills,channels,prompts,node-versions" />
            </FormField>
            <FormField label="索引文件名">
              <Input value={indexName} onChange={(e) => setIndexName(e.target.value)} placeholder="index.json" />
            </FormField>
          </div>
          <FormField
            label="写入 Token"
            hint={config?.github_token_set
              ? "已配置（留空保存则保持不变）；需要更换时粘贴新 token。"
              : "未配置：市场可看但不可管理（新建/发布/删除需要 token）。"}
          >
            <Input
              type="password"
              value={tokenInput}
              onChange={(e) => setTokenInput(e.target.value)}
              placeholder={config?.github_token_set ? "••••••（留空不改）" : "粘贴具备 Contents 读写权限的 GitHub token"}
            />
          </FormField>
          {effective && (
            <div className="space-y-1 rounded-md border bg-muted/30 p-3 text-xs">
              <div className="font-medium">当前生效</div>
              <div className="break-all text-muted-foreground">
                {effective.repo_url || config?.default_repo_url} @ {effective.branch}
              </div>
              <div className="flex flex-wrap gap-2 pt-1">
                <Badge variant={effective.enabled ? "default" : "secondary"}>{effective.enabled ? "市场可看" : "未启用"}</Badge>
                <Badge variant={effective.writable ? "default" : "outline"}>{effective.writable ? "可管理" : "只读"}</Badge>
                <Badge variant="outline">{effective.owner || "-"}/{effective.repo || "-"}</Badge>
              </div>
            </div>
          )}
        </CardContent>
      </Card>

      <Card className="shadow-none">
        <CardHeader className="pb-3"><CardTitle className="text-base">版本与更新</CardTitle></CardHeader>
        <CardContent className="space-y-3">
          <div className="grid gap-4 md:grid-cols-2">
            <div className="rounded-md border bg-muted/20 p-3 text-sm">
              <div className="text-xs text-muted-foreground">节点程序版本</div>
              <div className="mt-1 font-medium">{nodeVersion?.version ? `v${nodeVersion.version}` : "市场尚未发布"}</div>
              <div className="text-xs text-muted-foreground">更新日期：{nodeVersion?.updated_at || "-"}</div>
            </div>
            <div className="rounded-md border bg-muted/20 p-3 text-sm">
              <div className="text-xs text-muted-foreground">渠道模板</div>
              <div className="mt-1 font-medium">{channelCount === null ? "-" : `${channelCount} 个已发布`}</div>
              <div className="text-xs text-muted-foreground">按下方周期同步到本地缓存</div>
            </div>
          </div>
          {nodeVersion?.notes ? (
            <div className="rounded-md border p-3">
              <div className="text-xs font-medium text-muted-foreground">版本说明</div>
              <Textarea readOnly value={nodeVersion.notes} className="mt-2 resize-y font-mono text-xs" rows={4} />
            </div>
          ) : null}
        </CardContent>
      </Card>

      <Card className="shadow-none">
        <CardHeader className="pb-3"><CardTitle className="text-base">渠道目录自动同步</CardTitle></CardHeader>
        <CardContent className="space-y-4">
          <div className="flex items-center justify-between rounded-lg border p-3">
            <div>
              <div className="text-sm font-medium">自动同步</div>
              <div className="text-xs text-muted-foreground">关闭后不再按周期拉取，仍可在添加渠道页手动刷新。</div>
            </div>
            <Switch checked={autoSync} onCheckedChange={setAutoSync} />
          </div>
          <FormField label="同步周期（分钟）" hint="从市场 channels 模块同步到本地缓存的间隔，1–1440。">
            <Input
              type="number"
              min={1}
              max={1440}
              value={String(syncInterval)}
              onChange={(e) => setSyncInterval(Math.max(1, Math.min(1440, Number(e.target.value) || 10)))}
            />
          </FormField>
        </CardContent>
      </Card>

      {error ? <Alert variant="destructive"><AlertDescription>{error}</AlertDescription></Alert> : null}

      <div className="flex justify-end gap-2">
        <Button variant="outline" onClick={() => void load()} disabled={saving}>
          <RefreshCw className="mr-1 h-4 w-4" />重新加载
        </Button>
        <Button onClick={() => void save()} disabled={saving}>
          {saving ? <Spinner className="mr-2 size-4" /> : <Save className="mr-2 size-4" />}保存配置
        </Button>
      </div>
    </div>
  )
}
