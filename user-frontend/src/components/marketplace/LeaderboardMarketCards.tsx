/**
 * 市场里的榜单条目卡片。
 *
 * 市场列表有两个数据源，混在同一个网格里显示：
 * - GitHub 仓库的 ``index.json``（``MarketItem``）——我们自己维护的 manifest，有版本/发布者，没有热度。
 * - 外部榜单同步下来并发布的条目（``LeaderboardDiscoverItem``）——从 GitHub 抓的仓库，
 *   有 star/fork/语言/关键词这些热度事实，但没有 manifest。
 *
 * 所以热度只画在榜单条目上：不是榜单来的本来就没有这些数字，留空比补 0 诚实。
 * ``installable=false``（开发框架、研究程序、awesome 目录）只渲染成跳 GitHub 的卡片。
 */
import { useCallback, useEffect, useMemo, useState } from "react"
import type { LucideIcon } from "lucide-react"
import { ExternalLink, GitFork, Star } from "lucide-react"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent } from "@/components/ui/card"
import { fetchLeaderboardDiscover, type LeaderboardDiscoverItem } from "@/api/marketplaceRaw"

/** 榜单的 target_module 取值，与后端 ``classify()`` 的映射一致。 */
export type LeaderboardModule = "mcp" | "skill" | "plugin" | "prompt"

/**
 * 拉取某类已发布榜单条目。``enabled=false`` 时不发请求（市场 tab 没打开就别打服务端）。
 * 失败静默返回空——榜单挂了不该让整个市场列表报错。
 */
export function useLeaderboardMarket(
  targetModule: LeaderboardModule,
  options: { enabled?: boolean; reloadKey?: unknown } = {},
): { items: LeaderboardDiscoverItem[]; loading: boolean } {
  const { enabled = true, reloadKey } = options
  const [items, setItems] = useState<LeaderboardDiscoverItem[]>([])
  const [loading, setLoading] = useState(false)

  const load = useCallback(async () => {
    if (!enabled) {
      setItems([])
      return
    }
    setLoading(true)
    try {
      setItems(await fetchLeaderboardDiscover({ target_module: targetModule, limit: 200 }))
    } catch {
      setItems([])
    } finally {
      setLoading(false)
    }
  }, [enabled, targetModule])

  useEffect(() => { void load() }, [load, reloadKey])

  return { items, loading }
}

/** 按关键字过滤榜单条目（仓库名/描述/语言/关键词/场景）。空串返回原数组。 */
export function filterLeaderboardItems(
  items: LeaderboardDiscoverItem[],
  query: string,
): LeaderboardDiscoverItem[] {
  const q = query.trim().toLowerCase()
  if (!q) return items
  return items.filter((item) =>
    [item.repo_full_name, item.description, item.language, ...(item.topics || []), ...(item.use_cases || [])]
      .filter(Boolean)
      .some((field) => String(field).toLowerCase().includes(q)),
  )
}

/** 热度行：star / fork / 语言。三者都是榜单条目独有的事实。 */
function HeatRow({ item }: { item: LeaderboardDiscoverItem }) {
  return (
    <div className="flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
      <span className="inline-flex items-center gap-0.5">
        <Star className="size-3" />{item.stars.toLocaleString()}
      </span>
      <span className="inline-flex items-center gap-0.5">
        <GitFork className="size-3" />{item.forks.toLocaleString()}
      </span>
      {item.language ? <span>{item.language}</span> : null}
    </div>
  )
}

export function LeaderboardMarketCard({
  item,
  icon: Icon,
  installed,
  onInstall,
  installLabel = "下载",
}: {
  item: LeaderboardDiscoverItem
  icon: LucideIcon
  /** 本地已有同名资源。有则按钮置灰，避免重复下载。 */
  installed?: boolean
  /** 可安装条目的主操作。不传则只给「打开 GitHub」。 */
  onInstall?: (item: LeaderboardDiscoverItem) => void
  installLabel?: string
}) {
  const shortName = useMemo(() => item.repo_full_name.split("/").pop() || item.repo_full_name, [item.repo_full_name])
  const topics = (item.topics || []).slice(0, 4)

  return (
    <Card size="sm" className="shadow-none">
      <CardContent className="flex h-full flex-col p-4">
        <div className="mb-2 flex items-start gap-2">
          <div className="flex size-9 items-center justify-center rounded-md bg-muted">
            <Icon className="size-4" />
          </div>
          <div className="min-w-0 flex-1">
            <div className="flex items-center gap-1.5">
              <span className="truncate text-sm font-medium">{shortName}</span>
              <Badge variant="outline" className="shrink-0 text-[10px]">榜单</Badge>
              {!item.installable ? (
                <Badge variant="outline" className="shrink-0 text-[10px] text-muted-foreground">仅浏览</Badge>
              ) : null}
            </div>
            <div className="truncate text-[11px] text-muted-foreground">{item.repo_full_name}</div>
          </div>
        </div>

        <HeatRow item={item} />

        <p className="mb-3 mt-2 line-clamp-2 text-xs text-muted-foreground">
          {item.description || "暂无描述"}
        </p>

        {topics.length > 0 ? (
          <div className="mb-3 flex flex-wrap gap-1">
            {topics.map((topic) => (
              <Badge key={topic} variant="secondary" className="text-[10px]">{topic}</Badge>
            ))}
          </div>
        ) : null}

        <div className="mt-auto flex flex-wrap gap-2">
          <Button size="sm" variant="outline" asChild>
            <a href={item.repo_url} target="_blank" rel="noreferrer noopener">
              <ExternalLink className="size-3.5" />GitHub
            </a>
          </Button>
          {item.installable && onInstall ? (
            <Button size="sm" disabled={installed} onClick={() => !installed && onInstall(item)}>
              {installed ? "已下载" : installLabel}
            </Button>
          ) : null}
        </div>
      </CardContent>
    </Card>
  )
}
