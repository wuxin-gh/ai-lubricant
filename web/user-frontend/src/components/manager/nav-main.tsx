import { useEffect, useState } from "react"
import { Link, useLocation } from "react-router-dom"
import { useTranslation } from "react-i18next"

import {
  SidebarGroup,
  SidebarGroupLabel,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
} from "@/components/ui/sidebar"
import { IconReport, IconUsersGroup } from "@tabler/icons-react"
import {
  Activity,
  BarChart3,
  Bell,
  Boxes,
  FileText,
  FolderGit2,
  KeyRound,
  LayoutDashboard,
  MessagesSquare,
  Network,
  Route as RouteIcon,
  ScrollText,
  Server,
  Settings,
  ShieldCheck,
  Sparkles,
  Waypoints,
} from "lucide-react"
import { IS_OFFLINE_EDITION } from "@/utils/edition"
import { fetchUnreadCount } from "@/@admin-port/components/NotificationsDialog/NotificationsDialog"

// 统一的 /manager 管理端导航。不再区分「平台管理 / 团队管理」，改为按功能分组，
// 每组带小标题。团队协作项（MonkeyCode）与平台项（model-api）融合在同一套菜单里。
type NavItem = {
  to: string
  labelKey: string
  fallback: string
  icon: React.ComponentType<{ className?: string }>
  showBadge?: boolean
  offlineOnly?: boolean
}

type NavSection = {
  labelKey: string
  fallback: string
  items: NavItem[]
}

const NAV_SECTIONS: NavSection[] = [
  {
    labelKey: "managerNav.groups.overview",
    fallback: "概览",
    items: [
      { to: "/manager/overview", labelKey: "managerShell.nav.overview", fallback: "概览", icon: LayoutDashboard },
      { to: "/manager/data-dashboard", labelKey: "platformNav.dashboard", fallback: "数据看板", icon: BarChart3 },
    ],
  },
  {
    labelKey: "managerNav.groups.team",
    fallback: "团队协作",
    items: [
      { to: "/manager/projects", labelKey: "managerShell.nav.projects", fallback: "项目", icon: FolderGit2 },
      { to: "/manager/conversations", labelKey: "managerShell.nav.conversations", fallback: "对话", icon: MessagesSquare },
      { to: "/manager/members", labelKey: "managerShell.nav.members", fallback: "成员", icon: IconUsersGroup },
      { to: "/manager/skills", labelKey: "managerShell.nav.skills", fallback: "技能", icon: Sparkles },
      { to: "/manager/project-prompts", labelKey: "platformNav.projectPrompts", fallback: "项目提示词", icon: FileText },
      { to: "/manager/mcp-market", labelKey: "platformNav.mcpMarket", fallback: "MCP 市场", icon: Activity },
    ],
  },
  {
    labelKey: "managerNav.groups.models",
    fallback: "模型接入",
    items: [
      { to: "/manager/channels", labelKey: "platformNav.channels", fallback: "渠道", icon: Boxes },
      { to: "/manager/model-routing", labelKey: "platformNav.modelRouting", fallback: "自定义模型", icon: RouteIcon },
      { to: "/manager/model-metadata", labelKey: "platformNav.modelMetadata", fallback: "模型广场", icon: Waypoints },
      { to: "/manager/api-keys", labelKey: "platformNav.apiKeys", fallback: "API Keys", icon: KeyRound },
    ],
  },
  {
    labelKey: "managerNav.groups.ops",
    fallback: "运维监控",
    items: [
      { to: "/manager/request-logs", labelKey: "platformNav.requestLogs", fallback: "请求日志", icon: ScrollText },
      { to: "/manager/logs", labelKey: "managerShell.nav.logs", fallback: "系统日志", icon: IconReport },
      { to: "/manager/notifications", labelKey: "platformNav.notifications", fallback: "通知中心", icon: Bell, showBadge: true },
      { to: "/manager/security", labelKey: "platformNav.security", fallback: "安全", icon: ShieldCheck },
    ],
  },
  {
    labelKey: "managerNav.groups.system",
    fallback: "系统设置",
    items: [
      { to: "/manager/proxy-pool", labelKey: "platformNav.proxyPool", fallback: "代理池", icon: Network },
      { to: "/manager/nodes", labelKey: "platformNav.nodes", fallback: "执行节点", icon: Server },
      { to: "/manager/settings", labelKey: "managerShell.nav.settings", fallback: "设置", icon: Settings },
    ],
  },
]

export default function NavMain() {
  const location = useLocation()
  const { t } = useTranslation()
  const [unreadCount, setUnreadCount] = useState(0)

  useEffect(() => {
    let cancelled = false
    const load = () => {
      fetchUnreadCount()
        .then((count) => {
          if (!cancelled) setUnreadCount(count)
        })
        .catch(() => {})
    }
    load()
    const timer = setInterval(load, 30_000)
    return () => {
      cancelled = true
      clearInterval(timer)
    }
  }, [])

  return (
    <>
      {NAV_SECTIONS.map((section) => {
        const items = section.items.filter((item) => !item.offlineOnly || IS_OFFLINE_EDITION)
        if (items.length === 0) return null
        return (
          <SidebarGroup key={section.labelKey} className="group-data-[collapsible=icon]:hidden">
            <SidebarGroupLabel>{t(section.labelKey, section.fallback)}</SidebarGroupLabel>
            <SidebarMenu>
              {items.map((item) => {
                const Icon = item.icon
                return (
                  <SidebarMenuItem key={item.to}>
                    <SidebarMenuButton isActive={location.pathname === item.to} asChild>
                      <Link to={item.to}>
                        <Icon className="size-4" />
                        <span className="flex-1">{t(item.labelKey, item.fallback)}</span>
                        {item.showBadge && unreadCount > 0 && (
                          <span className="ml-auto flex h-5 min-w-5 items-center justify-center rounded-full bg-red-500 px-1.5 text-[10px] font-medium leading-none text-white">
                            {unreadCount > 99 ? "99+" : unreadCount}
                          </span>
                        )}
                      </Link>
                    </SidebarMenuButton>
                  </SidebarMenuItem>
                )
              })}
            </SidebarMenu>
          </SidebarGroup>
        )
      })}
    </>
  )
}
