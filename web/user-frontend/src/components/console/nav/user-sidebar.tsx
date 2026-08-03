import * as React from "react"
import NavBalance from "./nav-balance"
import NavCheckin from "./nav-checkin"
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
import { Bot, Blocks, ChevronDown, ChevronRight, MessageSquare, Settings, Wrench } from "lucide-react"
import { IS_OFFLINE_EDITION, IS_ONLINE_EDITION } from "@/utils/edition"
import { useTranslation } from "react-i18next"
import { useAppRuntime } from "@/components/app-runtime-provider"
import { Link, useLocation } from "react-router-dom"
import AgentManagerDialog from "@/pages/console/user/agent-manager-dialog"

// AI 工具导航项：聊天（多模态）、Agent 对话、我的工具、MCP 服务。Agent 对话下
// 进一步展开具体 Agent；会话列表由 Agent 对话页展示，不混在导航树里。
const AI_TOOL_ITEMS: { to: string; label: string; icon: React.ComponentType<{ className?: string }> }[] = [
  { to: "/console/chat", label: "聊天", icon: MessageSquare },
  { to: "/console/resources", label: "我的工具", icon: Wrench },
  { to: "/console/mcp", label: "MCP 服务", icon: Blocks },
]

const MONKEYCODE_REPOSITORY_URL = "https://github.com/chaitin/monkeycode"

export default function UserSidebar({ 
  ...props 
}: React.ComponentProps<typeof Sidebar>) {
  const { t } = useTranslation()
  const { open: settingsOpen, setOpen: setSettingsOpen } = useSettingsDialog()
  const { serverConfig } = useAppRuntime()
  const location = useLocation()
  const isCnRegion = serverConfig?.region === "cn"
  const [agents, setAgents] = React.useState<Array<{ id: number; name: string; display_name: string; enabled: boolean }>>([])
  const [agentsExpanded, setAgentsExpanded] = React.useState(false)
  const [agentManagerOpen, setAgentManagerOpen] = React.useState(false)
  const [agentManagerMode, setAgentManagerMode] = React.useState<"list" | "create" | "detail">("list")
  const [agentManagerAgentId, setAgentManagerAgentId] = React.useState<number | null>(null)
  const isAgentChatActive = location.pathname === "/console/agent-chat"
  const activeAgentId = new URLSearchParams(location.search).get("agentId")

  React.useEffect(() => {
    if (isAgentChatActive) setAgentsExpanded(true)
  }, [isAgentChatActive])

  const reloadSidebarAgents = React.useCallback(() => {
    fetch("/agent/agents", { credentials: "include" })
      .then((response) => response.ok ? response.json() : [])
      .then((items) => {
        if (Array.isArray(items)) setAgents(items.filter((item) => item?.enabled))
      })
      .catch(() => setAgents([]))
  }, [])

  React.useEffect(() => {
    let active = true
    fetch("/agent/agents", { credentials: "include" })
      .then((response) => response.ok ? response.json() : [])
      .then((items) => {
        if (active && Array.isArray(items)) setAgents(items.filter((item) => item?.enabled))
      })
      .catch(() => {
        if (active) setAgents([])
      })
    return () => { active = false }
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
            {AI_TOOL_ITEMS.map((item) => {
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
                {/* 点父项 = 打开「所有 Agent 配置」列表页 */}
                <SidebarMenuButton
                  tooltip="Agent 对话"
                  isActive={isAgentChatActive || agentManagerOpen}
                  onClick={() => {
                    setAgentManagerMode("list")
                    setAgentManagerAgentId(null)
                    setAgentManagerOpen(true)
                  }}
                >
                  <Bot className="size-4" />
                  <span>Agent 对话</span>
                </SidebarMenuButton>
                <button
                  type="button"
                  className="mr-1 flex size-7 shrink-0 items-center justify-center rounded-md text-muted-foreground hover:bg-sidebar-accent hover:text-primary"
                  title="创建 Agent"
                  onClick={() => {
                    setAgentManagerMode("create")
                    setAgentManagerAgentId(null)
                    setAgentManagerOpen(true)
                  }}
                >
                  <span className="text-lg leading-none">+</span>
                </button>
              </div>
              {agentsExpanded && (
                <SidebarMenuSub className="mr-0 gap-0.5 pl-2">
                  {agents.map((agent) => {
                    const active = location.pathname === "/console/agent-chat" && activeAgentId === String(agent.id)
                    return (
                      <SidebarMenuSubItem key={agent.id} className="group/agent-row flex items-center gap-1">
                        <SidebarMenuSubButton asChild size="sm" isActive={active} className="min-w-0 flex-1">
                          <Link to={`/console/agent-chat?agentId=${agent.id}`}>
                            <Bot className="size-3.5" />
                            <span className="truncate">{agent.display_name || agent.name}</span>
                          </Link>
                        </SidebarMenuSubButton>
                        <button
                          type="button"
                          className="mr-1 flex size-6 shrink-0 items-center justify-center rounded-md text-xs text-muted-foreground opacity-0 hover:bg-sidebar-accent hover:text-primary group-hover/agent-row:opacity-100"
                          title={`配置 ${agent.display_name || agent.name}`}
                          onClick={() => {
                            setAgentManagerMode("detail")
                            setAgentManagerAgentId(agent.id)
                            setAgentManagerOpen(true)
                          }}
                        >
                          <Settings className="size-3.5" />
                        </button>
                      </SidebarMenuSubItem>
                    )
                  })}
                </SidebarMenuSub>
              )}
            </SidebarMenuItem>
          </SidebarMenu>
        </SidebarGroup>
        <NavProject />
      </SidebarContent>
      <SidebarFooter className="md:p-0">
        {IS_ONLINE_EDITION && (
          <>
            <NavCheckin />
            {isCnRegion && (
              <>
                <NavInvite />
                <NavEssay />
              </>
            )}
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
        <NavBalance triggerMode="account" />
      </SidebarFooter>
    </Sidebar>
    <AgentManagerDialog
      open={agentManagerOpen}
      onOpenChange={setAgentManagerOpen}
      initialCreate={agentManagerMode === "create"}
      initialAgentId={agentManagerMode === "detail" ? agentManagerAgentId : null}
      detailOnly={agentManagerMode === "detail"}
      onChanged={reloadSidebarAgents}
    />
    </>
  )
}
