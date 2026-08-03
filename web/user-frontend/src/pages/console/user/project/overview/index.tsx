import { useCallback, useEffect, useRef, useState } from "react"
import { useParams, useSearchParams } from "react-router-dom"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import ProjectInfo from "@/components/console/project/project-info"
import { type DomainProject } from "@/api/Api"
import { apiRequest } from "@/utils/requestUtils"
import { toast } from "sonner"
import { isProjectRepoUnbound } from "@/utils/project"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { IconAlertCircle } from "@tabler/icons-react"
import ProjectOverviewInfoTab from "./info-tab"
import ProjectOverviewIssuesTab from "./issues-tab"
import ProjectOverviewTasksTab from "./tasks-tab"
import ProjectOverviewEditorTab from "./editor-tab"
import { useTranslation } from "react-i18next"

export default function ProjectOverviewPage() {
  const { t } = useTranslation()
  const { projectId = "" } = useParams<{ projectId: string }>()
  const projectIdRef = useRef(projectId)
  const [searchParams] = useSearchParams()
  const tabFromQuery = searchParams.get("tab") === "editors" ? "editors" : null
  const focusEditorId = searchParams.get("editor") || undefined
  // 侧边栏「+」跳过来时带 new=editor / new=session，由编辑器 tab 自动弹对应弹框。
  const autoOpen = searchParams.get("new") === "editor" ? "editor" : searchParams.get("new") === "session" ? "session" : undefined
  const [activeTab, setActiveTab] = useState(tabFromQuery || (focusEditorId ? "editors" : "info"))

  useEffect(() => {
    if (autoOpen) setActiveTab("editors")
  }, [autoOpen])

  const [project, setProject] = useState<DomainProject | undefined>(undefined)
  const [tasksRefreshKey, setTasksRefreshKey] = useState(0)

  useEffect(() => {
    projectIdRef.current = projectId
  }, [projectId])

  const fetchProject = useCallback(async () => {
    const requestedId = projectId
    await apiRequest("v1UsersProjectsDetail", {}, [requestedId], (resp) => {
      if (projectIdRef.current !== requestedId) return
      if (resp.code === 0) {
        setProject(resp.data)
      } else {
        toast.error(resp.message || t("projectOverview.toast.fetchProjectFailed"))
      }
    })
  }, [projectId, t])

  useEffect(() => {
    if (!projectId) {
      return
    }

    let active = true
    queueMicrotask(() => {
      if (!active) {
        return
      }
      setProject(undefined)
      fetchProject()
    })

    return () => {
      active = false
    }
  }, [fetchProject, projectId])

  const isRepoUnbound = isProjectRepoUnbound(project)

  if (projectId && project && isRepoUnbound) {
    return (
      <Empty className="bg-muted flex-1">
        <EmptyHeader>
          <EmptyMedia variant="icon">
            <IconAlertCircle className="size-6" />
          </EmptyMedia>
          <EmptyTitle>{t("projectOverview.unbound.title")}</EmptyTitle>
          <EmptyDescription>{t("projectOverview.unbound.description")}</EmptyDescription>
        </EmptyHeader>
      </Empty>
    )
  }

  return (
    <div className="flex flex-col gap-4 h-full w-full min-h-0">
      <ProjectInfo project={project} onRefresh={fetchProject} />
      <Tabs value={activeTab} onValueChange={setActiveTab} className="w-full flex-1 min-h-0 flex flex-col overflow-hidden">
        <TabsList>
          <TabsTrigger value="info">{t("projectOverview.tabs.info")}</TabsTrigger>
          <TabsTrigger value="issues">{t("projectOverview.tabs.issues")}</TabsTrigger>
          <TabsTrigger value="tasks">{t("projectOverview.tabs.tasks")}</TabsTrigger>
          <TabsTrigger value="editors">编辑器</TabsTrigger>
        </TabsList>
        <TabsContent value="info" className="mt-2 flex-1 min-h-0 flex flex-col overflow-hidden">
          <ProjectOverviewInfoTab projectId={projectId} project={project} />
        </TabsContent>
        <TabsContent value="issues" className="mt-2 flex-1 min-h-0 flex flex-col">
          <ProjectOverviewIssuesTab projectId={projectId} project={project} onTaskCreated={() => setTasksRefreshKey((k) => k + 1)} />
        </TabsContent>
        <TabsContent value="tasks" className="mt-2 flex-1 min-h-0 flex flex-col">
          <ProjectOverviewTasksTab projectId={projectId} refreshKey={tasksRefreshKey} />
        </TabsContent>
        <TabsContent value="editors" className="mt-2 flex-1 min-h-0 flex flex-col">
          <ProjectOverviewEditorTab projectId={projectId} focusEditorId={focusEditorId} autoOpen={autoOpen} />
        </TabsContent>
      </Tabs>
    </div>
  )
}
