import { useState, useRef, useEffect } from 'react'
import type { ChangeEvent, FormEvent, MouseEvent } from 'react'
import { useNavigate } from 'react-router-dom'
import { useThemeStore } from '../../store/themeStore'
import { useAuthStore } from '../../store/authStore'
import { changePassword, extractApiErrorMessage, logout } from '../../api/auth'
import { MainConfig } from '../../pages/MainConfig/MainConfig'
import { NotificationsDialog, fetchUnreadCount } from '../NotificationsDialog/NotificationsDialog'
import styles from './UserMenu.module.css'

const MIN_PASSWORD_LENGTH = 4

export function UserMenu() {
  const [isOpen, setIsOpen] = useState(false)
  const [isChangePwdOpen, setIsChangePwdOpen] = useState(false)
  const [isConfigOpen, setIsConfigOpen] = useState(false)
  const [isNotifOpen, setIsNotifOpen] = useState(false)
  const [unreadCount, setUnreadCount] = useState(0)
  const [oldPassword, setOldPassword] = useState('')
  const [newPassword, setNewPassword] = useState('')
  const [confirmPassword, setConfirmPassword] = useState('')
  const [changing, setChanging] = useState(false)
  const [changePwdError, setChangePwdError] = useState<string | null>(null)
  const menuRef = useRef<HTMLDivElement>(null)
  const navigate = useNavigate()
  const setTheme = useThemeStore((state) => state.setTheme)
  const clearAuth = useAuthStore((state) => state.clearAuth)

  const toggleMenu = (e: MouseEvent<HTMLButtonElement>) => {
    e.stopPropagation()
    setIsOpen((prev) => !prev)
  }

  const closeMenu = () => {
    setIsOpen(false)
  }

  const handleThemeChange = (theme: string) => {
    setTheme(theme)
    closeMenu()
  }

  const handleLogout = async () => {
    try {
      await logout()
      clearAuth()
      navigate('/login')
    } catch (error) {
      console.error('退出登录失败:', error)
      // 即使 API 失败也清除本地状态
      clearAuth()
      navigate('/login')
    } finally {
      closeMenu()
    }
  }

  const openChangePassword = () => {
    setOldPassword('')
    setNewPassword('')
    setConfirmPassword('')
    setChangePwdError(null)
    setIsChangePwdOpen(true)
    closeMenu()
  }

  const closeChangePassword = () => {
    if (changing) return
    setIsChangePwdOpen(false)
  }

  const handleChangePwd = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (changing) return
    if (!oldPassword.trim() || !newPassword.trim() || !confirmPassword.trim()) {
      setChangePwdError('请填写所有密码字段')
      return
    }
    if (newPassword.length < MIN_PASSWORD_LENGTH) {
      setChangePwdError(`新密码至少 ${MIN_PASSWORD_LENGTH} 位`)
      return
    }
    if (newPassword !== confirmPassword) {
      setChangePwdError('两次输入的新密码不一致')
      return
    }
    if (newPassword === oldPassword) {
      setChangePwdError('新密码不能与旧密码相同')
      return
    }
    setChanging(true)
    setChangePwdError(null)
    try {
      await changePassword(oldPassword, newPassword)
      window.alert('密码修改成功，下次登录请使用新密码。')
      setIsChangePwdOpen(false)
    } catch (err) {
      setChangePwdError(extractApiErrorMessage(err, '修改密码失败'))
    } finally {
      setChanging(false)
    }
  }

  const handleProjectDocs = () => {
    // 占位：暂不实现项目文档跳转
    console.log('项目文档功能待实现')
    closeMenu()
  }

  const handleNotifications = () => {
    setIsNotifOpen(true)
    closeMenu()
  }

  const handleNotifClose = () => {
    setIsNotifOpen(false)
    // 关闭后刷新未读数
    void fetchUnreadCount().then(setUnreadCount)
  }

  const handleOpenConfig = () => {
    setIsConfigOpen(true)
    closeMenu()
  }

  // 点击外部关闭菜单
  useEffect(() => {
    const handleClickOutside = (event: Event) => {
      if (menuRef.current && !menuRef.current.contains(event.target as Node)) {
        setIsOpen(false)
      }
    }

    if (isOpen) {
      document.addEventListener('click', handleClickOutside)
    }

    return () => {
      document.removeEventListener('click', handleClickOutside)
    }
  }, [isOpen])

  // 获取未读通知数
  useEffect(() => {
    void fetchUnreadCount().then(setUnreadCount)
  }, [])

  return (
    <div
      ref={menuRef}
      className={`${styles.userMenu} ${isOpen ? styles.open : ''}`}
    >
      <button
        className={styles.userTrigger}
        type="button"
        onClick={toggleMenu}
      >
        <span className={styles.userAvatar}>A</span>
        <span className={styles.userTriggerMain}>
          <span className={styles.userTriggerTitle}>管理员</span>
          <span className={styles.userTriggerSub}>文档、通知与账户</span>
        </span>
        <span className={styles.userTriggerCaret}>⌃</span>
      </button>
      <div className={styles.userPop}>
        <button
          className={styles.userMenuItem}
          type="button"
          onClick={handleOpenConfig}
        >
          <span className={styles.ico}>⚙️</span>全局配置
        </button>
        <button
          className={styles.userMenuItem}
          type="button"
          onClick={handleProjectDocs}
        >
          <span className={styles.ico}>📚</span>项目文档
        </button>
        <button
          className={styles.userMenuItem}
          type="button"
          onClick={handleNotifications}
        >
          <span className={styles.ico}>🔔</span>通知中心
          {unreadCount > 0 && <span className={styles.notifBadge}>{unreadCount}</span>}
        </button>
        <div className={styles.userMenuSep}></div>
        <button
          className={styles.userMenuItem}
          type="button"
          onClick={() => handleThemeChange('midnight')}
        >
          <span className={styles.ico}>🌙</span>深夜黑
        </button>
        <button
          className={styles.userMenuItem}
          type="button"
          onClick={() => handleThemeChange('slate')}
        >
          <span className={styles.ico}>🔷</span>蓝灰深色
        </button>
        <button
          className={styles.userMenuItem}
          type="button"
          onClick={() => handleThemeChange('emerald')}
        >
          <span className={styles.ico}>🟢</span>墨绿控制台
        </button>
        <button
          className={styles.userMenuItem}
          type="button"
          onClick={() => handleThemeChange('light')}
        >
          <span className={styles.ico}>☀️</span>明亮浅色
        </button>
        <div className={styles.userMenuSep}></div>
        <button
          className={styles.userMenuItem}
          type="button"
          onClick={openChangePassword}
        >
          <span className={styles.ico}>🔐</span>修改密码
        </button>
        <button
          className={`${styles.userMenuItem} ${styles.danger}`}
          type="button"
          onClick={handleLogout}
        >
          <span className={styles.ico}>↩</span>退出登录
        </button>
      </div>

      {isChangePwdOpen && (
        <div
          className={styles.pwdOverlay}
          onClick={(e) => {
            if (e.target === e.currentTarget) closeChangePassword()
          }}
        >
          <div
            className={styles.pwdDialog}
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-modal="true"
          >
            <div className={styles.pwdHeader}>
              <h2 className={styles.pwdTitle}>修改密码</h2>
              <button
                type="button"
                className={`${styles.pwdBtn} ${styles.pwdBtnGhost}`}
                onClick={closeChangePassword}
                disabled={changing}
              >
                关闭
              </button>
            </div>
            <form onSubmit={handleChangePwd} className={styles.pwdBody}>
              <div className={styles.pwdField}>
                <label className={styles.pwdLabel} htmlFor="user-old-password">旧密码</label>
                <input
                  id="user-old-password"
                  className={styles.pwdInput}
                  type="password"
                  value={oldPassword}
                  onChange={(e: ChangeEvent<HTMLInputElement>) => setOldPassword(e.target.value)}
                  disabled={changing}
                  autoComplete="current-password"
                  autoFocus
                />
              </div>
              <div className={styles.pwdField}>
                <label className={styles.pwdLabel} htmlFor="user-new-password">新密码（至少 {MIN_PASSWORD_LENGTH} 位）</label>
                <input
                  id="user-new-password"
                  className={styles.pwdInput}
                  type="password"
                  value={newPassword}
                  onChange={(e: ChangeEvent<HTMLInputElement>) => setNewPassword(e.target.value)}
                  disabled={changing}
                  autoComplete="new-password"
                />
              </div>
              <div className={styles.pwdField}>
                <label className={styles.pwdLabel} htmlFor="user-confirm-password">确认新密码</label>
                <input
                  id="user-confirm-password"
                  className={styles.pwdInput}
                  type="password"
                  value={confirmPassword}
                  onChange={(e: ChangeEvent<HTMLInputElement>) => setConfirmPassword(e.target.value)}
                  disabled={changing}
                  autoComplete="new-password"
                />
              </div>
              {changePwdError && <div className={styles.pwdError}>{changePwdError}</div>}
              <div className={styles.pwdActions}>
                <button
                  type="button"
                  className={`${styles.pwdBtn} ${styles.pwdBtnGhost}`}
                  onClick={closeChangePassword}
                  disabled={changing}
                >
                  取消
                </button>
                <button
                  type="submit"
                  className={`${styles.pwdBtn} ${styles.pwdBtnPrimary}`}
                  disabled={changing}
                  style={{ opacity: changing ? 0.65 : 1 }}
                >
                  {changing ? '提交中...' : '保存新密码'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
      {isConfigOpen && (
        <div
          className={styles.pwdOverlay}
          onClick={(e) => {
            if (e.target === e.currentTarget) setIsConfigOpen(false)
          }}
        >
          <div
            className={styles.configDialog}
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-modal="true"
          >
            <div className={styles.pwdHeader}>
              <h2 className={styles.pwdTitle}>全局配置</h2>
              <button
                type="button"
                className={`${styles.pwdBtn} ${styles.pwdBtnGhost}`}
                onClick={() => setIsConfigOpen(false)}
              >
                关闭
              </button>
            </div>
            <div className={styles.configBody}>
              <MainConfig />
            </div>
          </div>
        </div>
      )}

      <NotificationsDialog open={isNotifOpen} onClose={handleNotifClose} />
    </div>
  )
}
