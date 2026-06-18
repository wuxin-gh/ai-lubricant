import { useState, useRef, useEffect } from 'react'
import type { MouseEvent } from 'react'
import { useNavigate } from 'react-router-dom'
import { useThemeStore } from '../../store/themeStore'
import { useAuthStore } from '../../store/authStore'
import { logout } from '../../api/auth'
import styles from './UserMenu.module.css'

export function UserMenu() {
  const [isOpen, setIsOpen] = useState(false)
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

  const handleChangePwd = () => {
    // 占位：暂不实现修改密码功能
    console.log('修改密码功能待实现')
    closeMenu()
  }

  const handleProjectDocs = () => {
    // 占位：暂不实现项目文档跳转
    console.log('项目文档功能待实现')
    closeMenu()
  }

  const handleNotifications = () => {
    // 占位：暂不实现通知中心
    console.log('通知中心功能待实现')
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
          onClick={handleChangePwd}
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
    </div>
  )
}
