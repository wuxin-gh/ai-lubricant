/**
 * 榜单条目视图：草稿与已发布在一个列表里，用「状态」筛选切换，不拆两个 tab。
 *
 * 筛选就三个轴：
 * - 榜单（board）= 上游哪个榜抓来的，也是类型（同步时一比一映射 target_module）
 * - 状态（status）= 草稿 / 已发布 / 全部
 * - 仅浏览（installable=false）= 资源中心不给下载入口，但发布后照样给用户看
 *
 * 流程就是：看榜单 → 改（编辑弹窗）→ 发布。没有手动归类那一步。
 */
import { useCallback, useEffect, useState } from "react"
import { ExternalLink, Info, Pencil, Sparkles, Star } from "lucide-react"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent } from "@/components/ui/card"
import { Checkbox } from "@/components/ui/checkbox"
import { Empty } from "@/components/ui/empty"
import { Input } from "@/components/ui/input"
import { NativeSelect, NativeSelectOption } from "@/components/ui/native-select"
import { Spinner } from "@/components/ui/spinner"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import {
  fetchLeaderboardItems,
  fillLeaderboardLaunchSpec,
  publishLeaderboardItems,
  unpublishLeaderboardItems,
  type LeaderboardItem,
} from "@/api/marketplaceAdmin"
import { ALL_BOARDS, BOARD_LABELS, MODULE_LABELS } from "./leaderboard-labels"
import { LeaderboardItemDetail } from "./LeaderboardItemDetail"
import { LeaderboardItemInfo } from "./LeaderboardItemInfo"
import { toast } from "sonner"

type StatusFilter = "draft" | "published" | "all"
/** 仅浏览筛选：全部 / 只看仅浏览 / 只看可安装。 */
type BrowseFilter = "all" | "browse" | "installable"

export function LeaderboardItemsView({
  onCountsChange,
}: {
  onCountsChange?: (counts: { draft: number; published: number }) => void
}) {
  const [items, setItems] = useState<LeaderboardItem[]>([])
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(false)
  const [busyIds, setBusyIds] = useState<Set<number>>(new Set())
  const [selected, setSelected] = useState<Set<number>>(new Set())
  const [detail, setDetail] = useState<LeaderboardItem | null>(null)
  // 仓库信息（只读）单独一个弹窗，和编辑分开——看信息是决定要不要发，编辑是改好再发。
  const [infoItem, setInfoItem] = useState<LeaderboardItem | null>(null)

  const [board, setBoard] = useState("all")
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("draft")
  const [browseFilter, setBrowseFilter] = useState<BrowseFilter>("all")
  const [query, setQuery] = useState("")

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const list = await fetchLeaderboardItems({
        status: statusFilter === "all" ? undefined : statusFilter,
        board: board === "all" ? undefined : board,
        installable: browseFilter === "all" ? undefined : browseFilter === "installable",
        q: query.trim() || undefined,
        limit: 200,
      })
      setItems(list.items || [])
      setTotal(list.total || 0)
      onCountsChange?.({ draft: list.draft_count || 0, published: list.published_count || 0 })
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "榜单加载失败")
    } finally {
      setLoading(false)
    }
  }, [board, statusFilter, browseFilter, query, onCountsChange])

  useEffect(() => { void load() }, [load])

  // 筛选变了旧勾选已不在列表里，留着会导致「发布 3 项」发布了看不见的条目。
  useEffect(() => { setSelected(new Set()) }, [board, statusFilter, browseFilter, query])

  const withBusy = useCallback(async (id: number, fn: () => Promise<void>) => {
    setBusyIds((prev) => new Set(prev).add(id))
    try {
      await fn()
    } finally {
      setBusyIds((prev) => {
        const next = new Set(prev)
        next.delete(id)
        return next
      })
    }
  }, [])

  const toggle = (id: number) => {
    setSelected((prev) => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const allSelected = items.length > 0 && selected.size === items.length

  const handlePublish = async (ids: number[]) => {
    if (ids.length === 0) return
    try {
      const result = await publishLeaderboardItems(ids)
      const parts = [`已发布 ${result.count} 项`]
      if (result.skipped.length > 0) parts.push(`${result.skipped.length} 项已是发布态`)
      if (result.failed.length > 0) {
        parts.push(`${result.failed.length} 项失败`)
        toast.warning(parts.join("；"), {
          description: result.failed.map((f) => `#${f.id} ${f.error}`).join("\n"),
        })
      } else {
        toast.success(parts.join("；"))
      }
      setSelected(new Set())
      await load()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "发布失败")
    }
  }

  const handleUnpublish = async (ids: number[]) => {
    if (ids.length === 0) return
    try {
      const result = await unpublishLeaderboardItems(ids)
      toast.success(`已撤回 ${result.count} 项，用户侧立即不可见`)
      setSelected(new Set())
      await load()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "撤回失败")
    }
  }

  const handleFillLaunch = (item: LeaderboardItem) =>
    void withBusy(item.id, async () => {
      try {
        await fillLeaderboardLaunchSpec(item.id)
        toast.success("已提交给专用 agent，补出的启动方式是草稿，确认后再发布")
        await load()
      } catch (err) {
        toast.error(err instanceof Error ? err.message : "触发补全失败")
      }
    })

  return (
    <div className="space-y-4">
      {/* 榜单 tabs：一个榜就是一类，直接绑定，不再有「全部类型」那一层 */}
      <Tabs value={board} onValueChange={setBoard}>
        <TabsList>
          <TabsTrigger value="all">全部榜单</TabsTrigger>
          {ALL_BOARDS.map((b) => (
            <TabsTrigger key={b} value={b}>{BOARD_LABELS[b] || b}</TabsTrigger>
          ))}
        </TabsList>
      </Tabs>

      {/* 筛选 + 批量操作同一行 */}
      <div className="flex flex-wrap items-center gap-2">
        <NativeSelect
          value={statusFilter}
          onChange={(e) => setStatusFilter(e.target.value as StatusFilter)}
          className="h-9 w-32 text-sm"
        >
          <NativeSelectOption value="draft">草稿</NativeSelectOption>
          <NativeSelectOption value="published">已发布</NativeSelectOption>
          <NativeSelectOption value="all">全部状态</NativeSelectOption>
        </NativeSelect>
        <NativeSelect
          value={browseFilter}
          onChange={(e) => setBrowseFilter(e.target.value as BrowseFilter)}
          className="h-9 w-36 text-sm"
        >
          <NativeSelectOption value="all">全部条目</NativeSelectOption>
          <NativeSelectOption value="browse">仅浏览</NativeSelectOption>
          <NativeSelectOption value="installable">可安装</NativeSelectOption>
        </NativeSelect>
        <Input
          placeholder="搜索仓库/描述..."
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          className="w-44"
        />
        <div className="ml-auto flex gap-2">
          <Button size="sm" disabled={selected.size === 0} onClick={() => void handlePublish([...selected])}>
            批量发布（{selected.size}）
          </Button>
          <Button size="sm" variant="outline" disabled={selected.size === 0} onClick={() => void handleUnpublish([...selected])}>
            批量撤回（{selected.size}）
          </Button>
        </div>
      </div>

      {items.length > 0 && (
        <div className="flex flex-wrap items-center gap-2 rounded-md border px-3 py-2">
          <Checkbox
            checked={allSelected}
            onCheckedChange={() => setSelected(allSelected ? new Set() : new Set(items.map((i) => i.id)))}
          />
          <span className="text-sm text-muted-foreground">
            {selected.size > 0 ? `已选 ${selected.size} 项` : `本页 ${items.length} 项（共 ${total}）`}
          </span>
        </div>
      )}

      {loading && <Spinner />}
      {!loading && items.length === 0 && (
        <Empty>
          <div className="text-base font-medium">没有符合筛选的条目</div>
          <div className="text-sm text-muted-foreground">到「配置」tab 点「立即同步」从外部榜单拉一批，或放宽筛选条件</div>
        </Empty>
      )}

      {!loading && items.length > 0 && (
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
          {items.map((item) => {
            const busy = busyIds.has(item.id)
            const browseOnly = !item.installable
            const published = item.status === "published"
            return (
              <Card key={item.id} className={busy ? "opacity-60" : ""}>
                <CardContent className="space-y-2.5 p-4">
                  <div className="flex items-start gap-2">
                    <Checkbox checked={selected.has(item.id)} onCheckedChange={() => toggle(item.id)} className="mt-1" />
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5">
                        <span className="truncate font-semibold">{item.repo_full_name}</span>
                        <a
                          href={item.repo_url}
                          target="_blank"
                          rel="noreferrer noopener"
                          className="shrink-0 text-muted-foreground hover:text-foreground"
                          aria-label={`在 GitHub 打开 ${item.repo_full_name}`}
                        >
                          <ExternalLink className="h-3.5 w-3.5" />
                        </a>
                      </div>
                      <div className="flex items-center gap-2 text-xs text-muted-foreground">
                        <span className="flex items-center gap-0.5">
                          <Star className="h-3 w-3" />{item.stars.toLocaleString()}
                        </span>
                        {item.language ? <span>{item.language}</span> : null}
                        <span>{BOARD_LABELS[item.board] || item.board}</span>
                      </div>
                    </div>
                  </div>

                  {item.description ? (
                    <div className="line-clamp-2 text-sm text-muted-foreground">{item.description}</div>
                  ) : null}

                  <div className="flex flex-wrap gap-1">
                    {published ? (
                      <Badge variant="default" className="text-[10px]">已发布</Badge>
                    ) : (
                      <Badge variant="secondary" className="text-[10px]">草稿</Badge>
                    )}
                    {item.target_module ? (
                      <Badge variant="outline" className="text-[10px]">{MODULE_LABELS[item.target_module]}</Badge>
                    ) : null}
                    {browseOnly ? (
                      <Badge variant="outline" className="text-[10px] text-muted-foreground">仅浏览</Badge>
                    ) : null}
                    {item.launch_spec_status === "filled" ? (
                      <Badge variant="outline" className="text-[10px] text-emerald-600">启动方式已补</Badge>
                    ) : null}
                    {item.launch_spec_status === "failed" ? (
                      <Badge variant="outline" className="text-[10px] text-destructive">补全失败</Badge>
                    ) : null}
                  </div>

                  <div className="flex flex-wrap items-center gap-2 pt-1">
                    <Button size="sm" variant="ghost" disabled={busy} onClick={() => setInfoItem(item)}>
                      <Info className="mr-1 h-3 w-3" />信息
                    </Button>

                    <Button size="sm" variant="outline" disabled={busy} onClick={() => setDetail(item)}>
                      <Pencil className="mr-1 h-3 w-3" />编辑
                    </Button>

                    {item.target_module === "mcp" && item.launch_spec_status !== "filled" ? (
                      <Button size="sm" variant="outline" disabled={busy} onClick={() => handleFillLaunch(item)}>
                        <Sparkles className="mr-1 h-3 w-3" />补启动方式
                      </Button>
                    ) : null}

                    {published ? (
                      <Button size="sm" variant="ghost" disabled={busy} onClick={() => void handleUnpublish([item.id])}>撤回</Button>
                    ) : (
                      <Button size="sm" disabled={busy} onClick={() => void handlePublish([item.id])}>发布</Button>
                    )}
                  </div>
                </CardContent>
              </Card>
            )
          })}
        </div>
      )}

      <LeaderboardItemInfo
        item={infoItem}
        onClose={() => setInfoItem(null)}
        onEdit={(it) => setDetail(it)}
      />

      <LeaderboardItemDetail
        item={detail}
        onClose={() => setDetail(null)}
        onSaved={() => void load()}
        onFillLaunch={(it) => handleFillLaunch(it)}
        onPublish={(ids) => void handlePublish(ids)}
        onUnpublish={(ids) => void handleUnpublish(ids)}
      />
    </div>
  )
}
