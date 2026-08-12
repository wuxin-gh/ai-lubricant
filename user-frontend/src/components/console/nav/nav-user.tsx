import {
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
} from "@/components/ui/sidebar"
import { Button } from "@/components/ui/button"
import { ShieldCheck } from "lucide-react"
import { Link } from "react-router-dom"
import { useCommonData } from "@/components/console/data-provider"
import { cn } from "@/lib/utils"
import { useTranslation } from "react-i18next"
import { UserAvatar } from "@/components/common/user-avatar"

export default function NavUser({ className }: { className?: string }) {
  const { t } = useTranslation()
  const { user } = useCommonData()
  const unknownUser = t("consoleShell.user.unknown")
  const displayName = user?.name || user?.email?.split("@")[0] || unknownUser

  // 管理后台入口：role==admin（普通管理员）或存在应急管理员 token（紧急超管，
  // 无 C 端 session/role）均放行。点击进 model-api 管理端。
  const isEmergencyAdmin = !!localStorage.getItem("admin_access_token")
  const showAdminEntry = user?.role === "admin" || isEmergencyAdmin

  return (
    <SidebarMenu className={className}>
      <SidebarMenuItem className="flex items-center gap-1">
        <SidebarMenuButton
          size="lg"
          className={cn("flex-1 cursor-pointer", className)}
        >
          <UserAvatar
            className="h-8 w-8 rounded-lg"
            fallbackClassName="rounded-lg"
            user={user ? { avatar_url: user.avatar_url, name: user.name, email: user.email } : null}
            alt={displayName}
            emergencyAdmin={isEmergencyAdmin}
          />
          <div className="grid flex-1 text-left text-sm leading-tight">
            <span className="truncate font-medium">{displayName}</span>
          </div>
        </SidebarMenuButton>
        {showAdminEntry && (
          <Button
            variant="ghost"
            size="icon"
            className="size-8 shrink-0 group-data-[collapsible=icon]:hidden"
            title={t("consoleShell.sidebar.adminConsole", "管理后台")}
            asChild
          >
            <Link to="/manager/overview">
              <ShieldCheck className="size-4" />
            </Link>
          </Button>
        )}
      </SidebarMenuItem>
    </SidebarMenu>
  )
}
