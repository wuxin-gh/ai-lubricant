import {
  Avatar,
  AvatarFallback,
  AvatarImage,
} from "@/components/ui/avatar"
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

const OPEN_WALLET_DIALOG_EVENT = "open-wallet-dialog"

function normalizePlan(plan?: string | null) {
  if (plan === "pro") {
    return "pro"
  }
  if (plan === "ultra" || plan === "flagship") {
    return "ultra"
  }
  return "basic"
}

export default function NavUser({ className }: { className?: string }) {
  const { t } = useTranslation()
  const { user, subscription } = useCommonData()
  const planLabel = t(`consoleShell.rewards.plans.${normalizePlan(subscription?.plan)}`)
  const unknownUser = t("consoleShell.user.unknown")

  // 管理后台入口：role==admin（普通管理员）或存在应急管理员 token（紧急超管，
  // 无 C 端 session/role）均放行。点击进 model-api 管理端。
  const isEmergencyAdmin = !!localStorage.getItem("admin_access_token")
  const showAdminEntry = user?.role === "admin" || isEmergencyAdmin

  const handleOpenProfile = () => {
    window.dispatchEvent(new CustomEvent(OPEN_WALLET_DIALOG_EVENT, {
      detail: { section: "account" },
    }))
  }

  return (
    <SidebarMenu className={className}>
      <SidebarMenuItem className="flex items-center gap-1">
        <SidebarMenuButton
          size="lg"
          className={cn("flex-1 cursor-pointer", className)}
          onClick={handleOpenProfile}
        >
          <Avatar className="h-8 w-8 rounded-lg">
            <AvatarImage src={user?.avatar_url || "/logo-light.png"} alt={user?.name || unknownUser} />
            <AvatarFallback className="rounded-lg">{user?.name?.charAt(0) || "-"}</AvatarFallback>
          </Avatar>
          <div className="grid flex-1 text-left text-sm leading-tight">
            <span className="truncate font-medium">{user?.name || unknownUser}</span>
            <span className="truncate text-xs">{planLabel}</span>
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
