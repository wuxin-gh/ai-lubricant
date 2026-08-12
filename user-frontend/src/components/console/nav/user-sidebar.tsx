import * as React from "react"
import NavCommunity from "./nav-community"
import NavEssay from "./nav-essay"
import NavInvite from "./nav-invite"
import NavProject from "./nav-project"
import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
  SidebarMenuSub,
  SidebarMenuSubButton,
  SidebarMenuSubItem,
} from "@/components/ui/sidebar"
import { Badge } from "@/components/ui/badge"
import { useSettingsDialog } from "@/pages/console/user/settings-dialog-context"
import { Bot, Blocks, ChevronDown, ChevronRight, MessageSquare, Settings } from "lucide-react"
import { IS_OFFLINE_EDITION, IS_ONLINE_EDITION } from "@/utils/edition"
import { useTranslation } from "react-i18next"
import { useAppRuntime } from "@/components/app-runtime-provider"
import { Link, useLocation, useNavigate } from "react-router-dom"

// AI 工具导航项：聊天（多模态）、Agent 对话、资源中心。个人 MCP / Skill / 插件 /
// 提示词 / 市场 / CDP·邮箱工具统一收敛到资源中心页面；Agent 对话下展开具体 Agent。
const AI_TOOL_ITEMS: { to: string; label: string; icon: React.ComponentType<{ className?: string }> }[] = [
  { to: "/console/chat", label: "聊天", icon: MessageSquare },
  { to: "/console/mcp", label: "资源中心", icon: Blocks },
]

const MONKEYCODE_REPOSITORY_URL = "https://github.com/chaitin/monkeycode"

export default function UserSidebar({ 
  ...props 
}: React.ComponentProps<typeof Sidebar>) {
  const { t } = useTranslation()
  const { open: settingsOpen, setOpen: setSettingsOpen } = useSettingsDialog()
  const { serverConfig } = useAppRuntime()
  const location = useLocation()
  const navigate = useNavigate()
  const isCnRegion = serverConfig?.region === "cn"
  const [agents, setAgents] = React.useState<Array<{ id: number; name: string; display_name: string; enabled: boolean }>>([])
  const [agentsExpanded, setAgentsExpanded] = React.useState(false)
  const isAgentChatActive = location.pathname === "/console/agent-chat"
  const isAgentSectionActive = isAgentChatActive || location.pathname === "/console/agents"
  const activeAgentId = new URLSearchParams(location.search).get("agentId")

  React.useEffect(() => {
    if (isAgentSectionActive) setAgentsExpanded(true)
  }, [isAgentSectionActive])

  React.useEffect(() => {
    let active = true
    const load = () => {
      fetch("/agent/agents", { credentials: "include" })
        .then((response) => response.ok ? response.json() : [])
        .then((items) => {
          if (active && Array.isArray(items)) setAgents(items.filter((item) => item?.enabled))
        })
        .catch(() => {
          if (active) setAgents([])
        })
    }
    load()
    window.addEventListener("agent-manager:changed", load)
    return () => {
      active = false
      window.removeEventListener("agent-manager:changed", load)
    }
  }, [])
  // 品牌副标题与管理端侧边栏保持同一个来源（managerShell.brand.subtitle），
  // 不再按 region 在「长亭百智云 / CyberServal」之间切换，避免两端文案漂移。
  const brandSubtitleKey = "managerShell.brand.subtitle"
  const currentVersion = serverConfig?.current_version || t("consoleShell.sidebar.unknownVersion")
  const latestVersion = serverConfig?.latest_version || ""
  const hasUpdate = Boolean(serverConfig?.current_version && latestVersion && serverConfig.current_version !== latestVersion)

  return (
    <>
    <Sidebar variant="inset" collapsible="icon" {...props}>
      <SidebarHeader className="md:p-0">
        <SidebarMenu>
          <SidebarMenuItem>
            <SidebarMenuButton size="lg" asChild>
              <Link to="/console/tasks">
                <img src="/ai-lubricant.svg" alt="Ai Lubricant" className="size-8" />
                <div className="grid flex-1 text-left text-sm leading-tight">
                  <span className="truncate font-medium">Ai Lubricant</span>
                  <span className="truncate text-xs text-foreground/60">{t(brandSubtitleKey)}</span>
                </div>
              </Link>
            </SidebarMenuButton>
          </SidebarMenuItem>
        </SidebarMenu>
      </SidebarHeader>
      <SidebarContent className="p-2 md:p-0">
        <SidebarGroup>
          <SidebarGroupLabel>AI 工具</SidebarGroupLabel>
          <SidebarMenu>
            {AI_TOOL_ITEMS.slice(0, 1).map((item) => {
              const Icon = item.icon
              const active =
                location.pathname === item.to || location.pathname.startsWith(`${item.to}/`)
              return (
                <SidebarMenuItem key={item.to}>
                  <SidebarMenuButton tooltip={item.label} isActive={active} asChild>
                    <Link to={item.to}>
                      <Icon className="size-4" />
                      <span>{item.label}</span>
                    </Link>
                  </SidebarMenuButton>
                </SidebarMenuItem>
              )
            })}
            <SidebarMenuItem>
              <div className="flex items-center">
                <button
                  type="button"
                  className="ml-1 flex size-5 shrink-0 items-center justify-center text-muted-foreground/70 hover:text-primary"
                  aria-label={agentsExpanded ? "收起" : "展开"}
                  onClick={() => setAgentsExpanded((current) => !current)}
                >
                  {agentsExpanded ? <ChevronDown className="size-3.5" /> : <ChevronRight className="size-3.5" />}
                </button>
                {/* 点父项 = 打开「所有 Agent 配置」页面 */}
                <SidebarMenuButton
                  tooltip="Agent 对话"
                  isActive={isAgentSectionActive}
                  onClick={() => navigate("/console/agents")}
                >
                  <Bot className="size-4" />
                  <span>Agent 对话</span>
                </SidebarMenuButton>
                <button
                  type="button"
                  className="mr-1 flex size-7 shrink-0 items-center justify-center rounded-md text-muted-foreground hover:bg-sidebar-accent hover:text-primary"
                  title="创建 Agent"
                  onClick={() => navigate("/console/agents?create=1")}
                >
                  <span className="text-lg leading-none">+</span>
                </button>
              </div>
              {agentsExpanded && (
                <SidebarMenuSub className="mr-0 gap-0.5 pl-2">
                  {agents.map((agent) => {
                    const active = location.pathname === "/console/agent-chat" && activeAgentId === String(agent.id)
                    return (
                      <SidebarMenuSubItem key={agent.id}>
                        <SidebarMenuSubButton asChild size="sm" isActive={active} className="w-full">
                          <Link to={`/console/agent-chat?agentId=${agent.id}`}>
                            <Bot className="size-3.5 shrink-0" />
                            <span className="truncate">{agent.display_name || agent.name}</span>
                          </Link>
                        </SidebarMenuSubButton>
                      </SidebarMenuSubItem>
                    )
                  })}
                </SidebarMenuSub>
              )}
            </SidebarMenuItem>
            {AI_TOOL_ITEMS.slice(1).map((item) => {
              const Icon = item.icon
              const active =
                location.pathname === item.to || location.pathname.startsWith(`${item.to}/`)
              return (
                <SidebarMenuItem key={item.to}>
                  <SidebarMenuButton tooltip={item.label} isActive={active} asChild>
                    <Link to={item.to}>
                      <Icon className="size-4" />
                      <span>{item.label}</span>
                    </Link>
                  </SidebarMenuButton>
                </SidebarMenuItem>
              )
            })}
          </SidebarMenu>
        </SidebarGroup>
        <NavProject />
      </SidebarContent>
      <SidebarFooter className="md:p-0">
        {IS_ONLINE_EDITION && isCnRegion && (
          <>
            <NavInvite />
            <NavEssay />
          </>
        )}
        {IS_OFFLINE_EDITION && (
          <SidebarMenu className="group-data-[collapsible=icon]:hidden">
            <SidebarMenuItem>
              <div className="rounded-md border bg-muted/35 px-3 py-2 text-xs">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-muted-foreground">{t("consoleShell.sidebar.currentVersion")}</span>
                  <div className="flex min-w-0 items-center gap-1.5">
                    <span className="truncate font-medium">{currentVersion}</span>
                    {hasUpdate && (
                      <Badge asChild className="shrink-0">
                        <a href={MONKEYCODE_REPOSITORY_URL} target="_blank" rel="noreferrer">
                          {t("consoleShell.sidebar.update")}
                        </a>
                      </Badge>
                    )}
                  </div>
                </div>
              </div>
            </SidebarMenuItem>
          </SidebarMenu>
        )}
        <div className="flex items-stretch gap-2 group-data-[collapsible=icon]:flex-col">
          {IS_ONLINE_EDITION && isCnRegion && (
            <NavCommunity
              menuClassName="flex-[2]"
              itemClassName="h-full"
              buttonClassName="h-full py-1"
            />
          )}
          <SidebarMenu className="flex-1">
            <SidebarMenuItem className="h-full">
              <SidebarMenuButton
                tooltip={t("consoleShell.sidebar.settings")}
                isActive={settingsOpen}
                onClick={() => setSettingsOpen(true)}
                className="h-full py-1"
              >
                <Settings className="size-4" />
                <span>{t("consoleShell.sidebar.settings")}</span>
              </SidebarMenuButton>
            </SidebarMenuItem>
          </SidebarMenu>
        </div>
      </SidebarFooter>
    </Sidebar>
    </>
  )
}
