import { createBrowserRouter, Navigate, Outlet } from 'react-router-dom'
import { useAuthStore } from '../store/authStore'
import Login from '../pages/Login/Login'
import Layout from '../components/Layout/Layout'
import { Dashboard } from '../pages/Dashboard/Dashboard'
import { MainConfig } from '../pages/MainConfig/MainConfig'
import { ApiKeys } from '../pages/ApiKeys/ApiKeys'
import { ProxyPool } from '../pages/ProxyPool/ProxyPool'
import { Channels } from '../pages/Channels/Channels'
import { RelaySites } from '../pages/RelaySites/RelaySites'
import { ModelRouting } from '../pages/ModelRouting/ModelRouting'
import { ModelMetadata } from '../pages/ModelMetadata/ModelMetadata'
import { RequestLogs } from '../pages/RequestLogs/RequestLogs'
import { DataDashboard } from '../pages/DataDashboard/DataDashboard'
import { TestModel } from '../pages/TestModel/TestModel'
import { UsageGuide } from '../pages/UsageGuide/UsageGuide'

function ProtectedRoute() {
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated)
  if (!isAuthenticated) {
    return <Navigate to="/login" replace />
  }
  return <Outlet />
}

// ── 路由配置 ────────────────────────────────────────────────

const router = createBrowserRouter([
  {
    path: '/',
    element: <Navigate to="/dashboard" replace />,
  },
  {
    path: '/login',
    element: <Login />,
  },
  {
    element: <ProtectedRoute />,
    children: [
      {
        element: <Layout />,
        children: [
          { path: '/dashboard', element: <Dashboard /> },
          { path: '/main-config', element: <MainConfig /> },
          { path: '/api-keys', element: <ApiKeys /> },
          { path: '/proxy-pool', element: <ProxyPool /> },
          { path: '/channels', element: <Channels /> },
          { path: '/relay-sites', element: <RelaySites /> },
          { path: '/model-routing', element: <ModelRouting /> },
          { path: '/model-metadata', element: <ModelMetadata /> },
          { path: '/request-logs', element: <RequestLogs /> },
          { path: '/data-dashboard', element: <DataDashboard /> },
          { path: '/test-model', element: <TestModel /> },
          { path: '/usage-guide', element: <UsageGuide /> },
        ],
      },
    ],
  },
])

export { router }
