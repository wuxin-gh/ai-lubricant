import "@/styles/admin-scoped.css"
import { useEffect } from "react"
import { Outlet, useLocation } from "react-router-dom"
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbLink,
  BreadcrumbList,
  BreadcrumbPage,
  BreadcrumbSeparator,
} from "@/components/ui/breadcrumb"
import { Separator } from "@/components/ui/separator"
import {
  SidebarInset,
  SidebarProvider,
  SidebarTrigger,
} from "@/components/ui/sidebar"
import { Button } from "@/components/ui/button"
import { RefreshCw } from "lucide-react"
import ManagerSidebar from "@/components/manager/manager-sidebar"
import { Fragment } from "react/jsx-runtime"
import { ModeToggle } from "@/components/mode-toggle"
import { DebugModeToggle } from "@/components/manager/debug-mode-toggle"
import { useTranslation } from "react-i18next"
import { useTheme } from "@/components/theme-context"
import { useThemeStore } from "@/@admin-port/store/themeStore"

export default function ManagerConsolePage() {
  const location = useLocation()
  const { t } = useTranslation()
  // 把 shadcn 的明暗同步到 admin themeStore：themeStore.applyTheme 会写
  // document.body 的 theme-* class，portal 到 body 的 antd 弹窗（通知中心等）
  // 借此拿到与 shadcn 一致的浅/深色 CSS 变量与 antd 算法，配色统一。
  const { resolvedTheme } = useTheme()
  const setAdminTheme = useThemeStore((state) => state.setTheme)
  useEffect(() => {
    setAdminTheme(resolvedTheme === "dark" ? "slate" : "light")
  }, [resolvedTheme, setAdminTheme])

  const breadcrumbSegmentsMap: Record<
    string,
    { label: string; href?: string }[]
  > = {
    "/manager/overview": [
      { label: t("managerShell.nav.overview"), href: "/manager/overview" },
    ],
    "/manager/projects": [
      { label: t("managerShell.nav.projects"), href: "/manager/projects" },
    ],
    "/manager/tasks": [
      { label: t("managerShell.nav.projects"), href: "/manager/projects" },
    ],
    "/manager/conversations": [
      { label: t("managerShell.nav.conversations"), href: "/manager/conversations" },
    ],
    "/manager/members": [
      { label: t("managerShell.nav.members"), href: "/manager/members" },
    ],
    "/manager/skills": [
      { label: t("managerShell.nav.skills"), href: "/manager/skills" },
    ],
    "/manager/mcp": [
      { label: t("managerShell.nav.mcp"), href: "/manager/mcp" },
    ],
    "/manager/hosts": [
      { label: t("managerShell.nav.settings"), href: "/manager/settings" },
    ],
    "/manager/settings": [
      { label: t("managerShell.nav.settings"), href: "/manager/settings" },
    ],
    "/manager/models": [
      { label: t("managerShell.nav.settings"), href: "/manager/settings" },
    ],
    "/manager/images": [
      { label: t("managerShell.nav.settings"), href: "/manager/settings" },
    ],
    "/manager/oidc": [
      { label: t("managerShell.nav.settings"), href: "/manager/settings" },
    ],
    "/manager/logs": [
      { label: t("managerShell.nav.logs"), href: "/manager/logs" },
    ],
    // 平台管理（model-api）页面
    "/manager/data-dashboard": [{ label: "数据看板", href: "/manager/data-dashboard" }],
    "/manager/channels": [{ label: "渠道", href: "/manager/channels" }],
    "/manager/api-keys": [{ label: "API Keys", href: "/manager/api-keys" }],
    "/manager/notifications": [{ label: "通知中心", href: "/manager/notifications" }],
    "/manager/proxy-pool": [{ label: "代理池", href: "/manager/proxy-pool" }],
    "/manager/model-routing": [{ label: "自定义模型", href: "/manager/model-routing" }],
    "/manager/model-metadata": [{ label: "模型广场", href: "/manager/model-metadata" }],
    "/manager/request-logs": [{ label: "请求日志", href: "/manager/request-logs" }],
    "/manager/security": [{ label: "安全", href: "/manager/security" }],
    "/manager/mcp-market": [{ label: "MCP 市场", href: "/manager/mcp-market" }],
  }

  const normalizedPath =
    location.pathname !== "/" ? location.pathname.replace(/\/$/, "") : location.pathname

  const dynamicProjectDetail = normalizedPath.match(/^\/manager\/projects\/[^/]+$/)
  const breadcrumbSegments = dynamicProjectDetail
    ? [
        { label: t("managerShell.nav.projects"), href: "/manager/projects" },
        { label: t("managerProjectDetail.title") },
      ]
    : breadcrumbSegmentsMap[normalizedPath] ?? [{ label: t("managerShell.breadcrumb.fallback") }]

  return (
    <SidebarProvider className="h-svh overflow-hidden">
      <ManagerSidebar />
      <SidebarInset>
        <header className="flex h-16 shrink-0 items-center gap-2">
          <div className="flex h-full items-center gap-2 px-4">
            <SidebarTrigger className="-ml-1 shrink-0" />
            <Separator
              orientation="vertical"
              className="mr-2 h-4 self-center data-[orientation=vertical]:h-4 data-[orientation=vertical]:self-center"
            />
            <Breadcrumb>
              <BreadcrumbList>
                <BreadcrumbItem className="hidden md:block">
                  <BreadcrumbLink href="#">
                    Ai Lubricant
                  </BreadcrumbLink>
                </BreadcrumbItem>
                {breadcrumbSegments.map((segment, index) => {
                  const isLast = index === breadcrumbSegments.length - 1
                  return (
                    <Fragment key={`${segment.label}-${index}`}>
                      {index === 0 && (
                        <BreadcrumbSeparator className="hidden lg:block" />
                      )}
                      {index > 0 && <BreadcrumbSeparator />}
                      <BreadcrumbItem>
                        {isLast ? (
                          <BreadcrumbPage>{segment.label}</BreadcrumbPage>
                        ) : (
                          <BreadcrumbLink href={segment.href ?? "#"}>
                            {segment.label}
                          </BreadcrumbLink>
                        )}
                      </BreadcrumbItem>
                    </Fragment>
                  )
                })}
              </BreadcrumbList>
            </Breadcrumb>
          </div>
          <div className="ml-auto flex items-center gap-2 px-4">
            <Button
              variant="ghost"
              size="sm"
              onClick={() => window.location.reload()}
              title={t("managerShell.actions.refreshPage")}
            >
              <RefreshCw className="h-[1.2rem] w-[1.2rem]" />
              {t("managerShell.actions.refresh")}
            </Button>
            <DebugModeToggle />
            <ModeToggle />
          </div>
        </header>
        {/* platform-scope：把平台页内联读取的 admin 主题变量桥接为浅/深色，
            跟随 shadcn 壳，避免 Channels 等页整片变黑（见 admin-scoped.css）。 */}
        <div className="platform-scope flex min-h-0 flex-1 flex-col gap-4 overflow-hidden p-4 pt-0">
          <Outlet />
        </div>
      </SidebarInset>
    </SidebarProvider>
  )
}
