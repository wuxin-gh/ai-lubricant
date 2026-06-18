import type { ReactNode } from 'react';
import { Link, useLocation } from 'react-router-dom';
import styles from './Sidebar.module.css';
import { UserMenu } from '../UserMenu/UserMenu';

type NavItem = {
  page: string;
  label: string;
  icon: ReactNode;
};

const navItems: NavItem[] = [
  {
    page: 'dashboard',
    label: '仪表盘',
    icon: (
      <>
        <rect x="3" y="3" width="7" height="7" rx="1" />
        <rect x="14" y="3" width="7" height="7" rx="1" />
        <rect x="3" y="14" width="7" height="7" rx="1" />
        <rect x="14" y="14" width="7" height="7" rx="1" />
      </>
    ),
  },
  {
    page: 'main-config',
    label: '全局配置',
    icon: (
      <>
        <circle cx="12" cy="12" r="3" />
        <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
      </>
    ),
  },
  {
    page: 'api-keys',
    label: 'API Keys',
    icon: <path d="M21 2l-2 2m-7.61 7.61a5.5 5.5 0 1 1-7.778 7.778 5.5 5.5 0 0 1 7.777-7.777zm0 0L15.5 7.5m0 0l3 3L22 7l-3-3m-3.5 3.5L19 4" />,
  },
  {
    page: 'proxy-pool',
    label: '代理池',
    icon: (
      <>
        <circle cx="12" cy="12" r="10" />
        <line x1="2" y1="12" x2="22" y2="12" />
        <path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z" />
      </>
    ),
  },
  {
    page: 'channels',
    label: '渠道',
    icon: (
      <>
        <rect x="3" y="4" width="18" height="14" rx="2" />
        <path d="M7 8h10M7 12h6M8 20h8" />
      </>
    ),
  },
  {
    page: 'relay-sites',
    label: '中转站',
    icon: (
      <>
        <path d="M4 6h16M4 12h16M4 18h16" />
        <circle cx="8" cy="6" r="1" />
        <circle cx="8" cy="12" r="1" />
        <circle cx="8" cy="18" r="1" />
      </>
    ),
  },
  {
    page: 'model-routing',
    label: '模型路由/分组',
    icon: (
      <>
        <path d="M4 7h6a4 4 0 0 1 4 4v6" />
        <path d="M4 17h6a4 4 0 0 0 4-4V7" />
        <path d="M18 5l3 2-3 2" />
        <path d="M18 15l3 2-3 2" />
      </>
    ),
  },
  {
    page: 'model-metadata',
    label: '模型广场',
    icon: (
      <>
        <path d="M12 2l9 4.5v11L12 22l-9-4.5v-11L12 2z" />
        <path d="M3 7l9 4.5L21 7" />
        <path d="M12 22V11.5" />
      </>
    ),
  },
  {
    page: 'request-logs',
    label: '请求日志',
    icon: (
      <>
        <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
        <path d="M14 2v6h6" />
        <path d="M8 13h8M8 17h8M8 9h2" />
      </>
    ),
  },
  {
    page: 'data-dashboard',
    label: '数据看板',
    icon: (
      <>
        <path d="M3 3v18h18" />
        <rect x="7" y="12" width="3" height="5" />
        <rect x="12" y="8" width="3" height="9" />
        <rect x="17" y="5" width="3" height="12" />
      </>
    ),
  },
  {
    page: 'test-model',
    label: '测试模型',
    icon: <path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z" />,
  },
  {
    page: 'usage-guide',
    label: '使用方法',
    icon: (
      <>
        <path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20" />
        <path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z" />
        <path d="M8 7h8M8 11h8M8 15h5" />
      </>
    ),
  },
];

function isActive(pathname: string, page: string) {
  return pathname === `/${page}` || pathname.startsWith(`/${page}/`) || (pathname === '/' && page === 'dashboard');
}

export default function Sidebar() {
  const { pathname } = useLocation();

  return (
    <div className={styles.sidebar}>
      <div className={styles.brand}>
        <span className={styles.dot}></span>
        Model API Admin
      </div>
      <nav className={styles.nav} id="sidebarNav">
        {navItems.map((item) => (
          <Link
            key={item.page}
            to={`/${item.page}`}
            className={`${styles.navItem} ${isActive(pathname, item.page) ? styles.active : ''}`}
            data-page={item.page}
          >
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
              {item.icon}
            </svg>
            {item.label}
          </Link>
        ))}
      </nav>
      <div className={styles.footer}><UserMenu /></div>
    </div>
  );
}
