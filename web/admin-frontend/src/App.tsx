import { App as AntApp, ConfigProvider } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { RouterProvider } from 'react-router-dom'
import { router } from './app/router'
import { useThemeStore } from './store/themeStore'
import { buildAntdTheme } from './styles/antdTheme'

function App() {
  const theme = useThemeStore((state) => state.theme)

  return (
    <ConfigProvider locale={zhCN} theme={buildAntdTheme(theme)}>
      <AntApp>
        <RouterProvider router={router} />
      </AntApp>
    </ConfigProvider>
  )
}

export default App
