/**
 * 外部榜单同步配置面板（市场管理页的「配置」父级 tab）。
 *
 * 同步状态与「立即同步」按钮也在这里——同步是配置的直接结果（配了仓库/间隔/agent 才有东西同步），
 * 放在候选池顶部会让人以为是候选池的操作。
 *
 * 表单全下拉化：启用勾选、仓库（默认/自定义）、榜单多选、间隔档位、agent 下拉。
 * 保存只发 leaderboard_* 字段——仓库源/token 仍由资源中心那一份管，这里不碰，否则
 * 会把资源中心的仓库地址/写入 token 冲掉（updateMarketplaceSourceConfig 是部分更新）。
 */
import { useCallback, useEffect, useState } from "react"
import { RefreshCw, Save } from "lucide-react"
import { Alert, AlertDescription } from "@/components/ui/alert"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { NativeSelect, NativeSelectOption } from "@/components/ui/native-select"
import { Spinner } from "@/components/ui/spinner"
import { getMarketplaceSourceConfig, updateMarketplaceSourceConfig } from "@/@admin-port/api/globalConfig"
import { listAgents, type AgentInstance } from "@/api/agentClient"
import {
  fetchLeaderboardStatus,
  triggerLeaderboardSync,
  type LeaderboardStatus,
} from "@/api/marketplaceAdmin"
import { ALL_BOARDS, BOARD_LABELS, INTERVAL_OPTIONS } from "./leaderboard-labels"
import { toast } from "sonner"

const AGENT_NONE = "0"

export function LeaderboardConfigPanel({ onSaved }: { onSaved?: () => void }) {
  const [config, setConfig] = useState<Awaited<ReturnType<typeof getMarketplaceSourceConfig>> | null>(null)
  const [agents, setAgents] = useState<AgentInstance[]>([])
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  // 同步状态：展示上次同步结果 + 驱动「立即同步」按钮的禁用态。
  const [syncStatus, setSyncStatus] = useState<LeaderboardStatus | null>(null)
  const [syncing, setSyncing] = useState(false)

  const [enabled, setEnabled] = useState(false)
  // 仓库：用默认时存 "default" 标记，保存时映射成空串（后端用 default_leaderboard_repo）。
  const [repoMode, setRepoMode] = useState<"default" | "custom">("default")
  const [repoCustom, setRepoCustom] = useState("")
  const [boards, setBoards] = useState<string[]>([])
  const [interval, setInterval] = useState(24)
  const [agentId, setAgentId] = useState<string>(AGENT_NONE)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const [source, agentList, status] = await Promise.all([
        getMarketplaceSourceConfig(),
        listAgents(),
        fetchLeaderboardStatus().catch(() => null),
      ])
      setConfig(source)
      setAgents(agentList.filter((a) => a.enabled))
      setSyncStatus(status)
      setEnabled(!!source.leaderboard_sync_enabled)
      const repo = source.leaderboard_repo || ""
      const def = source.default_leaderboard_repo || ""
      if (repo && repo !== def) {
        setRepoMode("custom")
        setRepoCustom(repo)
      } else {
        setRepoMode("default")
        setRepoCustom("")
      }
      const rawBoards = (source.leaderboard_boards || "").split(",").map((b) => b.trim()).filter(Boolean)
      setBoards(rawBoards.filter((b) => (ALL_BOARDS as readonly string[]).includes(b)))
      // 后端默认 24；若配置落在档位之外，退到 24（档位里没有的值无法回显）
      const iv = source.leaderboard_sync_interval_hours || 24
      setInterval(INTERVAL_OPTIONS.some((o) => o.value === iv) ? iv : 24)
      setAgentId(String(source.leaderboard_launch_agent_id || AGENT_NONE))
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "加载配置失败")
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { void load() }, [load])

  const toggleBoard = (board: string) => {
    setBoards((prev) => (prev.includes(board) ? prev.filter((b) => b !== board) : [...prev, board]))
  }

  // 同步只写草稿，不做发布；同步后刷新状态卡，让上次同步时间/草稿计数立刻抬上来。
  const handleSync = async () => {
    setSyncing(true)
    try {
      await triggerLeaderboardSync()
      toast.success("同步完成，新条目已进候选池（草稿）")
      const st = await fetchLeaderboardStatus().catch(() => null)
      setSyncStatus(st)
      onSaved?.()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "同步失败")
    } finally {
      setSyncing(false)
    }
  }

  const save = async () => {
    setSaving(true)
    try {
      await updateMarketplaceSourceConfig({
        leaderboard_sync_enabled: enabled,
        // 选「默认」时传空串，后端 source_config 用 default_leaderboard_repo 兜底；
        // 选「自定义」时传管理员填的 owner/repo。
        leaderboard_repo: repoMode === "default" ? "" : repoCustom.trim(),
        // 全不选=留空，后端按默认全同步五个。
        leaderboard_boards: boards.join(","),
        leaderboard_sync_interval_hours: interval,
        leaderboard_launch_agent_id: agentId === AGENT_NONE ? 0 : Number(agentId),
      })
      toast.success("外部榜单同步配置已保存，定时同步会按新配置运行")
      await load()
      onSaved?.()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "保存失败")
    } finally {
      setSaving(false)
    }
  }

  if (loading) {
    return <div className="flex justify-center py-12"><Spinner className="size-6" /></div>
  }

  const notConfigured = syncStatus !== null && !syncStatus.configured

  return (
    <div className="space-y-4">
      {/* 同步状态卡：同步是配置的直接结果，放这里而不是候选池顶部。 */}
      <Card className="shadow-none">
        <CardContent className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 py-3 text-sm">
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
            {notConfigured ? (
              <span className="text-amber-600">同步未启用——在下方打开并保存后才会抓外部榜单</span>
            ) : (
              <>
                <span className="text-muted-foreground">
                  仓库 <span className="font-mono text-foreground">{syncStatus?.repo || "-"}</span>
                </span>
                <span className="text-muted-foreground">每 {syncStatus?.interval_hours ?? 24} 小时同步</span>
                <span className="text-muted-foreground">
                  补全 agent {syncStatus?.launch_agent_id ? `#${syncStatus.launch_agent_id}` : <span className="text-amber-600">未配置</span>}
                </span>
                <span className="text-muted-foreground">草稿池 {syncStatus?.draft_count ?? 0} 条</span>
                {syncStatus?.last_sync?.ran_at ? (
                  <span className="text-muted-foreground">
                    上次 {syncStatus.last_sync.ran_at}
                    {syncStatus.last_sync.ok === false ? <span className="text-destructive"> 失败</span> : null}
                  </span>
                ) : null}
              </>
            )}
          </div>
          <Button size="sm" variant="outline" disabled={syncing || notConfigured} onClick={() => void handleSync()}>
            <RefreshCw className={`mr-1 h-4 w-4 ${syncing ? "animate-spin" : ""}`} />
            {syncing ? "同步中..." : "立即同步"}
          </Button>
        </CardContent>
      </Card>

      <Alert>
        <AlertDescription>
          打开后定时把 Agent-Leaderboard 的仓库元数据全量同步成本地候选池草稿。同步只落草稿，
          任何条目都要管理员在「草稿池」里显式发布后才对用户可见。不打开则本部署完全不抓外部榜单。
          仓库源与写入 token 仍在「资源中心 → 配置」维护，这里只管榜单同步。
        </AlertDescription>
      </Alert>

      <Card className="shadow-none">
        <CardHeader className="pb-3"><CardTitle className="text-base">外部榜单同步</CardTitle></CardHeader>
        <CardContent className="space-y-4">
          <label className="flex items-center gap-2 text-sm font-medium cursor-pointer">
            <Checkbox checked={enabled} onCheckedChange={(v) => setEnabled(v === true)} />
            启用外部榜单同步
          </label>

          <div className="grid gap-4 md:grid-cols-2">
            <div>
              <Label>榜单仓库</Label>
              <NativeSelect value={repoMode} onChange={(e) => setRepoMode(e.target.value as "default" | "custom")} disabled={!enabled}>
                <NativeSelectOption value="default">默认仓库（{config?.default_leaderboard_repo || "jaychempan/Agent-Leaderboard"}）</NativeSelectOption>
                <NativeSelectOption value="custom">自定义仓库…</NativeSelectOption>
              </NativeSelect>
            </div>
            <div>
              <Label>同步间隔</Label>
              <NativeSelect value={String(interval)} onChange={(e) => setInterval(Number(e.target.value))} disabled={!enabled}>
                {INTERVAL_OPTIONS.map((o) => (
                  <NativeSelectOption key={o.value} value={String(o.value)}>{o.label}</NativeSelectOption>
                ))}
              </NativeSelect>
            </div>
          </div>

          {repoMode === "custom" ? (
            <div>
              <Label>自定义仓库地址（owner/repo）</Label>
              <Input
                value={repoCustom}
                onChange={(e) => setRepoCustom(e.target.value)}
                placeholder="owner/repo"
                disabled={!enabled}
              />
            </div>
          ) : null}

          <div>
            <Label>同步榜单</Label>
            <p className="mb-2 text-xs text-muted-foreground">勾选要同步的榜单；全不选=全同步五个。frameworks/research 多为仅浏览条目。</p>
            <div className="flex flex-wrap gap-4">
              {ALL_BOARDS.map((board) => (
                <label key={board} className="flex items-center gap-2 text-sm cursor-pointer">
                  <Checkbox
                    checked={boards.includes(board)}
                    onCheckedChange={() => toggleBoard(board)}
                    disabled={!enabled}
                  />
                  {BOARD_LABELS[board] || board}
                </label>
              ))}
            </div>
            {boards.length > 0 ? (
              <div className="mt-2 flex flex-wrap gap-1">
                {boards.map((b) => <Badge key={b} variant="outline" className="text-[10px]">{BOARD_LABELS[b] || b}</Badge>)}
              </div>
            ) : null}
          </div>

          <div>
            <Label>补全启动方式的专用 agent</Label>
            <p className="mb-2 text-xs text-muted-foreground">MCP 条目需要可连接的启动方式，由这个 agent 读 README 补到草稿；未配置则补全接口会拒绝。必须是专用 agent，不能用通用 agent 顶替。</p>
            <NativeSelect value={agentId} onChange={(e) => setAgentId(e.target.value)} disabled={!enabled}>
              <NativeSelectOption value={AGENT_NONE}>未配置（补全接口将拒绝）</NativeSelectOption>
              {agents.map((a) => (
                <NativeSelectOption key={a.id} value={String(a.id)}>
                  {a.display_name || a.name}（#{a.id}）
                </NativeSelectOption>
              ))}
            </NativeSelect>
          </div>
        </CardContent>
      </Card>

      <div className="flex justify-end">
        <Button onClick={() => void save()} disabled={saving}>
          {saving ? <Spinner className="mr-2 size-4" /> : <Save className="mr-2 h-4 w-4" />}保存配置
        </Button>
      </div>
    </div>
  )
}
