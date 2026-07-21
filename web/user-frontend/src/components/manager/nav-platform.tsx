import { Link, useLocation } from "react-router-dom"

import {
  SidebarGroup,
  SidebarGroupLabel,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
} from "@/components/ui/sidebar"
import {
  Activity,
  BarChart3,
  BookOpen,
  Boxes,
  KeyRound,
  Network,
  Radio,
  Route as RouteIcon,
  ScrollText,
  ShieldCheck,
  Waypoints,
} from "lucide-react"

// 平台管理（model-api）导航项。数据层复用 @admin/api，视图为 shadcn。
// 与 MonkeyCode 的团队管理项（NavTeams）并列在同一个 /manager 侧边栏，
// 融合为一个管理端，不刻意区分平台/团队。
const PLATFORM_ITEMS: { to: string; labelKey: string; fallback: string; icon: React.ComponentType<{ className?: string }> }[] = [
  { to: "/manager/data-dashboard", labelKey: "platformNav.dashboard", fallback: "数据看板", icon: BarChart3 },
  { to: "/manager/channels", labelKey: "platformNav.channels", fallback: "渠道", icon: Boxes },
  { to: "/manager/api-keys", labelKey: "platformNav.apiKeys", fallback: "API Keys", icon: KeyRound },
  { to: "/manager/proxy-pool", labelKey: "platformNav.proxyPool", fallback: "代理池", icon: Network },
  { to: "/manager/relay-sites", labelKey: "platformNav.relaySites", fallback: "中转站", icon: Radio },
  { to: "/manager/model-routing", labelKey: "platformNav.modelRouting", fallback: "自定义模型", icon: RouteIcon },
  { to: "/manager/model-metadata", labelKey: "platformNav.modelMetadata", fallback: "模型广场", icon: Waypoints },
  { to: "/manager/request-logs", labelKey: "platformNav.requestLogs", fallback: "请求日志", icon: ScrollText },
  { to: "/manager/security", labelKey: "platformNav.security", fallback: "安全", icon: ShieldCheck },
  { to: "/manager/mcp-market", labelKey: "platformNav.mcpMarket", fallback: "MCP 市场", icon: Activity },
  { to: "/manager/usage-guide", labelKey: "platformNav.usageGuide", fallback: "使用方法", icon: BookOpen },
]

export default function NavPlatform() {
  const location = useLocation()

  return (
    <SidebarGroup className="group-data-[collapsible=icon]:hidden">
      <SidebarGroupLabel>平台管理</SidebarGroupLabel>
      <SidebarMenu>
        {PLATFORM_ITEMS.map((item) => {
          const Icon = item.icon
          return (
            <SidebarMenuItem key={item.to}>
              <SidebarMenuButton isActive={location.pathname === item.to} asChild>
                <Link to={item.to}>
                  <Icon className="size-4" />
                  <span>{item.fallback}</span>
                </Link>
              </SidebarMenuButton>
            </SidebarMenuItem>
          )
        })}
      </SidebarMenu>
    </SidebarGroup>
  )
}
