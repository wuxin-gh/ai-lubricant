import { useCallback, useEffect, useRef, useState } from "react"
import { useNavigate } from "react-router-dom"
import dayjs from "dayjs"
import { toast } from "sonner"

import { listUserTasks, type UserTaskSummary } from "@/api/userTaskClient"
import { Badge } from "@/components/ui/badge"
import { Empty, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from "@/components/ui/empty"
import { Item, ItemContent, ItemDescription, ItemFooter, ItemHeader, ItemTitle } from "@/components/ui/item"
import { Spinner } from "@/components/ui/spinner"
import { IconListDetails } from "@tabler/icons-react"

const PAGE_SIZE = 24

export default function ProjectOverviewTasksTab({ projectId, refreshKey }: { projectId: string; refreshKey?: number }) {
  const navigate = useNavigate()
  const [tasks, setTasks] = useState<UserTaskSummary[]>([])
  const [page, setPage] = useState(1)
  const [hasMore, setHasMore] = useState(true)
  const [loading, setLoading] = useState(false)
  const [initialLoading, setInitialLoading] = useState(true)
  const loadingRef = useRef(false)
  const sentinelRef = useRef<HTMLDivElement>(null)

  const fetchTasks = useCallback(async (nextPage: number, append: boolean) => {
    if (!projectId || loadingRef.current) return
    loadingRef.current = true; setLoading(true)
    try {
      const result = await listUserTasks({ project_id: projectId, page: nextPage, page_size: PAGE_SIZE })
      setTasks((current) => append ? [...current, ...result.rows] : result.rows)
      setHasMore(nextPage * PAGE_SIZE < result.total)
      setPage(nextPage)
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "加载任务失败")
    } finally { loadingRef.current = false; setLoading(false); setInitialLoading(false) }
  }, [projectId])

  useEffect(() => { setTasks([]); setInitialLoading(true); void fetchTasks(1, false) }, [fetchTasks, refreshKey])
  useEffect(() => {
    const el = sentinelRef.current; if (!el) return
    const observer = new IntersectionObserver((entries) => {
      if (entries[0]?.isIntersecting && hasMore && !loading) void fetchTasks(page + 1, true)
    }, { rootMargin: "200px" })
    observer.observe(el); return () => observer.disconnect()
  }, [fetchTasks, hasMore, loading, page])

  if (initialLoading && tasks.length === 0) return <div className="flex flex-1 items-center justify-center"><Spinner className="size-8" /></div>
  if (tasks.length === 0) return <Empty className="flex-1 border"><EmptyHeader><EmptyMedia variant="icon"><IconListDetails /></EmptyMedia><EmptyTitle>暂无开发任务</EmptyTitle><EmptyDescription>从项目顶部或侧边栏创建第一个任务。</EmptyDescription></EmptyHeader></Empty>

  return <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-auto"><div className="grid w-full grid-cols-[repeat(auto-fill,minmax(350px,1fr))] gap-4">
    {tasks.map((task) => <Item variant="outline" key={task.id} className="group cursor-pointer hover:border-primary/50" onClick={() => navigate(`/console/task/${task.id}`)}><ItemContent><ItemHeader className="items-start gap-2"><ItemTitle className="min-w-0 flex-1 truncate font-normal group-hover:text-primary">{task.title || task.content || "未命名任务"}</ItemTitle><Badge variant={task.status === "processing" ? "default" : "outline"}>{task.status}</Badge></ItemHeader><ItemDescription className="truncate">{task.provider} · {task.model_id || task.models?.[0] || "默认模型"}</ItemDescription></ItemContent><ItemFooter className="flex justify-between border-t pt-3 text-xs text-muted-foreground"><span>{task.node_id || "未绑定节点"}</span><span>{task.created_at ? dayjs(task.created_at).fromNow() : ""}</span></ItemFooter></Item>)}
  </div><div ref={sentinelRef} className="flex justify-center py-8">{loading && <Spinner />}</div></div>
}
