import {
  ChevronsUpDown,
  LogOut,
  Settings,
  Bell,
  ExternalLink,
  ShieldUser,
} from "lucide-react"

import {
  Avatar,
  AvatarFallback,
  AvatarImage,
} from "@/components/ui/avatar"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import {
  SidebarMenu,
  SidebarMenuButton,
  SidebarMenuItem,
} from "@/components/ui/sidebar"
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle
} from "@/components/ui/alert-dialog"
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import React from "react"
import { apiRequest } from "@/utils/requestUtils"
import { useNavigate } from "react-router-dom"
import { IconLockCode } from "@tabler/icons-react"
import { Input } from "@/components/ui/input"
import { Label } from "@/components/ui/label"
import { Button } from "@/components/ui/button"
import { Spinner } from "@/components/ui/spinner"
import { toast } from "sonner"
import { useTranslation } from "react-i18next"
import PlatformPageEmbed from "@/components/manager/platform-page-embed"
import { MainConfig as AdminMainConfig } from "@admin/pages/MainConfig/MainConfig"
import { NotificationsDialog, fetchUnreadCount } from "@admin/components/NotificationsDialog/NotificationsDialog"

export default function NavManager() {
  const { t } = useTranslation()
  const [userEmail, setUserEmail] = React.useState<string>('');
  const [teamName, setTeamName] = React.useState<string>('');
  const [userName, setUserName] = React.useState<string>('');
  const [showLogoutDialog, setShowLogoutDialog] = React.useState(false);
  const [showChangePasswordDialog, setShowChangePasswordDialog] = React.useState(false);
  const [showConfigDialog, setShowConfigDialog] = React.useState(false);
  const [showNotifDialog, setShowNotifDialog] = React.useState(false);
  const [currentPassword, setCurrentPassword] = React.useState<string>('');
  const [newPassword, setNewPassword] = React.useState<string>('');
  const [confirmPassword, setConfirmPassword] = React.useState<string>('');
  const [changingPassword, setChangingPassword] = React.useState<boolean>(false);
  const [unreadCount, setUnreadCount] = React.useState<number>(0);
  const navigate = useNavigate()

  // localStorage 存在 admin_access_token 即为紧急管理员（超级管理员）登录。
  const isEmergencyAdmin = !!localStorage.getItem('admin_access_token');

  // 拉取未读通知数，挂载时及通知中心开关变化后刷新。
  const refreshUnreadCount = React.useCallback(() => {
    fetchUnreadCount()
      .then((count) => setUnreadCount(count))
      .catch(() => setUnreadCount(0));
  }, []);

  React.useEffect(() => {
    apiRequest('v1TeamsUsersStatusList', {}, [], (resp) => {
      if (resp.code === 0) {
        setUserEmail(resp.data?.user?.email || '');
        setTeamName(resp.data?.team?.name || '');
        setUserName(resp.data?.user?.name || '');
        // 后端 status 返回 team:{id,name}，历史上误读 team_id；两者都兜底。
        localStorage.setItem('teamid', resp.data?.team?.id || resp.data?.team?.team_id || '');
      } else {
        toast.error(t("managerShell.account.fetchFailed", { message: resp.message || t("managerShell.common.unknownError") }));
      }
    })
  }, [t]);

  // 挂载时拉取未读数；通知中心开关变化后重新拉取。
  React.useEffect(() => {
    refreshUnreadCount();
  }, [refreshUnreadCount, showNotifDialog]);

  // 头像首字母取用户名优先，其次邮箱、团队名，避免整体显示 '-'。
  const avatarInitial = (userName || userEmail || teamName || '?').charAt(0).toUpperCase();
  // 顶行显示：紧急管理员固定「超级管理员」；否则用户名缺失时回退邮箱本地名。
  const displayName = isEmergencyAdmin
    ? t("managerShell.account.superAdmin", "超级管理员")
    : (userName || (userEmail ? userEmail.split('@')[0] : t("managerShell.account.unknownUser", "用户")));

  const handleLogout = () => {
    apiRequest('v1TeamsUsersLogoutCreate', {}, [], (resp) => {
      if (resp.code === 0) {
        navigate('/');
      } else {
        toast.error(t("managerShell.account.logout.failed", { message: resp.message || t("managerShell.common.unknownError") }));
      }
    });
  };

  const handleChangePassword = async () => {
    if (newPassword !== confirmPassword) {
      toast.error(t("managerShell.account.changePassword.passwordMismatch"));
      return;
    }

    if (newPassword.length < 6) {
      toast.error(t("managerShell.account.changePassword.passwordTooShort", { count: 6 }))
      return;
    }

    setChangingPassword(true)
    await apiRequest('v1TeamsUsersPasswordsChangeUpdate', {
      current_password: currentPassword,
      new_password: newPassword,
    }, [], (resp) => {
      if (resp.code === 0) {
        toast.success(t("managerShell.account.changePassword.success"));
        setShowChangePasswordDialog(false);
        setCurrentPassword('');
        setNewPassword('');
        setConfirmPassword('');
      } else {
        toast.error(t("managerShell.account.changePassword.failed", { message: resp.message || t("managerShell.common.unknownError") }))
      }
    })
    setChangingPassword(false)
  }

  return (
    <>
      <SidebarMenu>
        <SidebarMenuItem className="flex items-center gap-1">
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <SidebarMenuButton
                size="lg"
                className="flex-1 data-[state=open]:bg-sidebar-accent data-[state=open]:text-sidebar-accent-foreground"
              >
                <div className="relative">
                  <Avatar className="size-8 rounded-lg">
                    <AvatarImage alt={displayName} />
                    <AvatarFallback className="rounded-lg">
                      {isEmergencyAdmin ? <ShieldUser className="size-4" /> : avatarInitial}
                    </AvatarFallback>
                  </Avatar>
                  {unreadCount > 0 && (
                    <span className="absolute -top-1 -right-1 flex min-w-4 h-4 items-center justify-center rounded-full bg-red-500 px-1 text-[10px] font-medium leading-none text-white">
                      {unreadCount > 99 ? '99+' : unreadCount}
                    </span>
                  )}
                </div>
                <div className="grid flex-1 text-left text-sm leading-tight">
                  <span className="truncate font-medium">
                    {displayName}
                    {teamName ? ` · ${teamName}` : ''}
                  </span>
                  <span className="text-muted-foreground truncate text-xs">
                    {userEmail}
                  </span>
                </div>
                <ChevronsUpDown className="ml-auto size-4" />
              </SidebarMenuButton>
            </DropdownMenuTrigger>
            <DropdownMenuContent
              className="w-(--radix-dropdown-menu-trigger-width) min-w-56 rounded-lg"
              side="top"
              align="end"
              sideOffset={4}
            >
              <DropdownMenuLabel className="p-0 font-normal">
                <div className="flex items-center gap-2 px-1 py-1.5 text-left text-sm">
                  <Avatar className="size-8 rounded-lg">
                    <AvatarImage alt={displayName} />
                    <AvatarFallback className="rounded-lg">
                      {isEmergencyAdmin ? <ShieldUser className="size-4" /> : avatarInitial}
                    </AvatarFallback>
                  </Avatar>
                  <div className="grid flex-1 text-left text-sm leading-tight">
                    <span className="truncate font-medium">
                      {displayName}
                      {teamName ? ` · ${teamName}` : ''}
                    </span>
                    <span className="text-muted-foreground truncate text-xs">
                      {userEmail}
                    </span>
                  </div>
                </div>
              </DropdownMenuLabel>
              <DropdownMenuSeparator />
              <DropdownMenuItem onClick={() => setShowConfigDialog(true)}>
                <Settings />
                {t("managerShell.account.globalConfig", "全局配置")}
              </DropdownMenuItem>
              <DropdownMenuItem onClick={() => setShowNotifDialog(true)}>
                <Bell />
                {t("managerShell.account.notifications", "通知中心")}
              </DropdownMenuItem>
              <DropdownMenuSeparator />
              <DropdownMenuItem onClick={() => setShowChangePasswordDialog(true)}>
                <IconLockCode />
                {t("managerShell.account.changePassword.title")}
              </DropdownMenuItem>
              <DropdownMenuSeparator />
              <DropdownMenuItem onClick={() => setShowLogoutDialog(true)}>
                <LogOut />
                {t("managerShell.account.logout.action")}
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
          {/* 切换至前端（用户控制台）快捷按钮，放在头像旁。 */}
          <Button
            variant="ghost"
            size="icon"
            className="size-8 shrink-0"
            title={t("managerShell.account.switchToConsole", "切换到前端页面")}
            onClick={() => navigate('/console')}
          >
            <ExternalLink className="size-4" />
          </Button>
          <AlertDialog open={showLogoutDialog} onOpenChange={setShowLogoutDialog}>
            <AlertDialogContent>
              <AlertDialogHeader>
                <AlertDialogTitle>{t("managerShell.account.logout.confirmTitle")}</AlertDialogTitle>
                <AlertDialogDescription>
                  {t("managerShell.account.logout.confirmDescription")}
                </AlertDialogDescription>
              </AlertDialogHeader>
              <AlertDialogFooter>
                <AlertDialogCancel>{t("managerShell.common.cancel")}</AlertDialogCancel>
                <AlertDialogAction onClick={handleLogout}>
                  {t("managerShell.account.logout.confirmAction")}
                </AlertDialogAction>
              </AlertDialogFooter>
            </AlertDialogContent>
          </AlertDialog>
          <Dialog open={showChangePasswordDialog} onOpenChange={setShowChangePasswordDialog}>
            <DialogContent>
              <DialogHeader>
                <DialogTitle>{t("managerShell.account.changePassword.title")}</DialogTitle>
              </DialogHeader>
              <div className="space-y-4">
                <div className="space-y-2">
                  <Label htmlFor="current-password">{t("managerShell.account.changePassword.currentPassword")}</Label>
                  <Input
                    id="current-password"
                    type="password"
                    placeholder={t("managerShell.account.changePassword.currentPasswordPlaceholder")}
                    value={currentPassword}
                    onChange={(e) => setCurrentPassword(e.target.value)}
                    autoComplete="current-password"
                  />
                </div>
                <div className="space-y-2">
                  <Label htmlFor="new-password">{t("managerShell.account.changePassword.newPassword")}</Label>
                  <Input
                    id="new-password"
                    type="password"
                    placeholder={t("managerShell.account.changePassword.newPasswordPlaceholder")}
                    value={newPassword}
                    onChange={(e) => setNewPassword(e.target.value)}
                    autoComplete="new-password"
                  />
                </div>
                <div className="space-y-2">
                  <Label htmlFor="confirm-password">{t("managerShell.account.changePassword.confirmPassword")}</Label>
                  <Input
                    id="confirm-password"
                    type="password"
                    placeholder={t("managerShell.account.changePassword.confirmPasswordPlaceholder")}
                    value={confirmPassword}
                    onChange={(e) => setConfirmPassword(e.target.value)}
                    autoComplete="new-password"
                  />
                </div>
              </div>
              <DialogFooter>
                <Button
                  variant="outline"
                  onClick={() => {
                    setShowChangePasswordDialog(false);
                    setCurrentPassword('');
                    setNewPassword('');
                    setConfirmPassword('');
                  }}
                >
                  {t("managerShell.common.cancel")}
                </Button>
                <Button
                  onClick={handleChangePassword}
                  disabled={changingPassword || !currentPassword || !newPassword || !confirmPassword}
                >
                  {changingPassword && <Spinner className="size-4 mr-2" />}
                  {t("managerShell.account.changePassword.confirmAction")}
                </Button>
              </DialogFooter>
            </DialogContent>
          </Dialog>
        </SidebarMenuItem>
      </SidebarMenu>

      {/* 全局配置（model-api MainConfig，antd 经 PlatformPageEmbed 隔离内嵌）。 */}
      <Dialog open={showConfigDialog} onOpenChange={setShowConfigDialog}>
        <DialogContent className="max-w-[min(1400px,95vw)] max-h-[90vh] overflow-auto">
          <DialogHeader>
            <DialogTitle>{t("managerShell.account.globalConfig", "全局配置")}</DialogTitle>
          </DialogHeader>
          {/* platform-scope：把内嵌 antd 页面的 admin 主题变量桥接为跟随 shadcn 明暗，保持配色一致。 */}
          <div className="platform-scope">
            <PlatformPageEmbed>
              <AdminMainConfig />
            </PlatformPageEmbed>
          </div>
        </DialogContent>
      </Dialog>

      {/* 通知中心：admin 的 antd 弹窗自带 Modal，用 open/onClose 控制。 */}
      {showNotifDialog && (
        <div className="platform-scope">
          <PlatformPageEmbed>
            <NotificationsDialog open={showNotifDialog} onClose={() => setShowNotifDialog(false)} />
          </PlatformPageEmbed>
        </div>
      )}
    </>
  )
}
