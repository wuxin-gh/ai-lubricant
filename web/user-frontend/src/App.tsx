import { Route, BrowserRouter, Routes, Navigate, useParams } from "react-router-dom"
import { ThemeProvider, ThemePathListener } from "@/components/theme-provider"
import LoginPage from "@/pages/login"
import WelcomePage from "@/pages/welcome"
import UserConsolePage from "@/pages/console/user/page"
import ManagerConsolePage from "@/pages/console/manager/page"
import TasksPage from "@/pages/console/user/tasks"
import IDEIDE from "@/pages/console/user/ide-ide"
import GitBotsPage from "@/pages/console/user/git-bots"
import TerminalPage from "@/pages/console/user/terminal"
import FileManagerPage from "@/pages/console/user/file-manager"
import { Toaster } from "@/components/ui/sonner"
import SharedTerminalPage from "@/pages/shared-terminal"
import TeamManagerMembers from "./pages/console/manager/members"
import TeamManagerSettings from "./pages/console/manager/settings"
import TeamManagerLogs from "@/pages/console/manager/logs"
import TeamManagerOverview from "./pages/console/manager/overview"
import TeamManagerProjects from "./pages/console/manager/projects"
import TeamManagerTasks from "./pages/console/manager/tasks"
import TeamManagerConversations from "./pages/console/manager/conversations"
import TeamManagerLicense from "./pages/console/manager/license"
import TeamManagerSkills from "./pages/console/manager/skills"
import TeamOIDCLoginPage from "./pages/team-oidc-login"
import ResetPasswordPage from "./pages/resetpassword"
import FindPasswordPage from "./pages/findpassword"
import PlaygroundPage from "./pages/playground"
import PublicTaskPage from "./pages/public-task"
import PostCreatePage from "./pages/post-create"
import ProjectOverviewPage from "./pages/console/user/project/overview"
import TaskDetailPage from "./pages/console/user/task/task-detail"
import PrivacyPolicyPage from "./pages/privacy-policy"
import UserAgreementPage from "./pages/user-agreement"
import SelfHostingPage from "./pages/self-hosting"
import { TooltipProvider } from "@/components/ui/tooltip"
import { IS_OFFLINE_EDITION } from "@/utils/edition"
import { SiteRegionPrompt } from "@/components/site-region-prompt"
import { ManagerProtectedRoute } from "@/components/admin-console-shell"
import PlatformPageEmbed from "@/components/manager/platform-page-embed"
import ManagerLoginPage from "@/pages/manager-login"
// 聊天 / Agent 对话仍是 antd（归用户侧，经 PlatformPageEmbed 隔离内嵌）。
import { TestModel as AdminTestModel } from "@admin/pages/TestModel/TestModel"
import { AgentChat as AdminAgentChat } from "@admin/pages/AgentChat/AgentChat"
// 平台管理页已从 antd 重写为 shadcn，融入统一 /manager 管理端，数据层复用 @admin/api。
import { ApiKeys } from "@/pages/manager/platform/ApiKeys"
import { ProxyPool } from "@/pages/manager/platform/ProxyPool"
import { Channels } from "@/pages/manager/platform/Channels"
import { RelaySites } from "@/pages/manager/platform/RelaySites"
import { ModelRouting } from "@/pages/manager/platform/ModelRouting"
import { ModelMetadata } from "@/pages/manager/platform/ModelMetadata"
import { RequestLogs } from "@/pages/manager/platform/RequestLogs"
import { DataDashboard } from "@/pages/manager/platform/DataDashboard"
import { UsageGuide } from "@/pages/manager/platform/UsageGuide"
import { Security } from "@/pages/manager/platform/Security"
import { McpMarket } from "@/pages/manager/platform/McpMarket"

function TaskDetailRoute() {
  const { taskId } = useParams()
  return <TaskDetailPage key={taskId} />
}

function App() {
  return (
    <ThemeProvider defaultTheme="system" storageKey="monkeycode-theme">
      <TooltipProvider>
        <BrowserRouter>
          <ThemePathListener />
          <Routes>
            <Route path="/" element={IS_OFFLINE_EDITION ? <Navigate to="/login" replace /> : <WelcomePage />} />
            <Route path="/playground" element={<PlaygroundPage />} />
            <Route path="/playground/create" element={<PostCreatePage />} />
            <Route path="/privacy-policy" element={<PrivacyPolicyPage />} />
            <Route path="/user-agreement" element={<UserAgreementPage />} />
            <Route path="/self-hosting" element={<SelfHostingPage />} />
            <Route path="/tasks/public" element={<PublicTaskPage />} />
            <Route path="/login" element={<LoginPage />} />
            <Route path="/team-login/:teamId" element={<TeamOIDCLoginPage />} />
            <Route path="/findpassword" element={<FindPasswordPage />} />
            <Route path="/resetpassword" element={<ResetPasswordPage />} />
            <Route path="/console" element={<UserConsolePage />}>
              <Route index element={<Navigate to="/console/tasks" replace />} />
              <Route path="tasks" element={<TasksPage />} />
              <Route path="task/:taskId" element={<TaskDetailRoute />} />
              <Route path="project/:projectId" element={<ProjectOverviewPage />} />
              <Route path="gitbot" element={<GitBotsPage />} />
              <Route path="ide" element={<IDEIDE />} />
              {/* 聊天 / Agent 对话归用户侧（model-api 现有页，antd 形态经
                  PlatformPageEmbed 隔离内嵌；后续 shadcn 重写替换，路由不变）。 */}
              <Route path="test-model" element={<PlatformPageEmbed><AdminTestModel /></PlatformPageEmbed>} />
              <Route path="agent-chat" element={<PlatformPageEmbed><AdminAgentChat /></PlatformPageEmbed>} />
            </Route>
            <Route path="/console/terminal" element={<TerminalPage />} />
            <Route path="/console/files" element={<FileManagerPage />} />
            <Route path="/sharedterminal" element={<SharedTerminalPage />} />
            <Route path="/manager" element={<ManagerProtectedRoute><ManagerConsolePage /></ManagerProtectedRoute>}>
              <Route index element={<Navigate to="/manager/overview" replace />} />
              <Route path="overview" element={<TeamManagerOverview />} />
              <Route path="projects" element={<TeamManagerProjects />} />
              <Route path="tasks" element={<TeamManagerTasks />} />
              <Route path="conversations" element={<TeamManagerConversations />} />
              <Route path="members" element={<TeamManagerMembers />} />
              <Route path="skills" element={<TeamManagerSkills />} />
              <Route path="mcp" element={<Navigate to="/manager/mcp-market" replace />} />
              <Route path="settings" element={<TeamManagerSettings />} />
              <Route path="hosts" element={<Navigate to="/manager/settings" replace />} />
              <Route path="images" element={<Navigate to="/manager/settings" replace />} />
              <Route path="models" element={<Navigate to="/manager/settings" replace />} />
              <Route path="logs" element={<TeamManagerLogs />} />
              <Route path="manager" element={<Navigate to="/manager/members" replace />} />
              <Route path="oidc" element={<Navigate to="/manager/settings" replace />} />
              <Route
                path="license"
                element={
                  IS_OFFLINE_EDITION ? (
                    <TeamManagerLicense />
                  ) : (
                    <Navigate to="/manager/overview" replace />
                  )
                }
              />
              {/* 平台管理（model-api）：融入同一个 /manager 管理端。已从 antd
                  重写为 shadcn，数据层复用 @admin/api。聊天/agent 归用户侧
                  （/console），不放这里。 */}
              <Route path="data-dashboard" element={<DataDashboard />} />
              <Route path="channels" element={<Channels />} />
              <Route path="api-keys" element={<ApiKeys />} />
              <Route path="proxy-pool" element={<ProxyPool />} />
              <Route path="relay-sites" element={<RelaySites />} />
              <Route path="model-routing" element={<ModelRouting />} />
              <Route path="model-metadata" element={<ModelMetadata />} />
              <Route path="request-logs" element={<RequestLogs />} />
              <Route path="security" element={<Security />} />
              <Route path="mcp-market" element={<McpMarket />} />
              <Route path="usage-guide" element={<UsageGuide />} />
            </Route>
            {/* 应急管理员登录（单密码）。用于还没有 role=admin 的 C 端用户时进管理端。
                登录成功后进入统一的 /manager 管理端。只有一个管理端（/manager/*），
                这里只是它的应急密码登录入口。 */}
            <Route path="/manager/login" element={<ManagerLoginPage />} />
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
        </BrowserRouter>
        <SiteRegionPrompt />
        <Toaster position="top-center" />
      </TooltipProvider>
    </ThemeProvider>
  )
}

export default App
