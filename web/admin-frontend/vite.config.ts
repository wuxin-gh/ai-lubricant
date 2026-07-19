import { defineConfig, type ViteDevServer } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'
import fs from 'fs/promises'

const appRoutes = [
  '/login',
  '/api-keys',
  '/proxy-pool',
  '/channels',
  '/relay-sites',
  '/model-routing',
  '/model-metadata',
  '/request-logs',
  '/data-dashboard',
  '/test-model',
  '/agent-chat',
  '/llm-manage',
  '/security',
  '/mcp-market',
  '/usage-guide',
]

function spaDevFallback() {
  return {
    name: 'spa-dev-fallback',
    configureServer(server: ViteDevServer) {
      server.middlewares.use(async (req, res, next) => {
        const pathname = req.url?.split('?')[0] ?? ''
        if (!appRoutes.includes(pathname)) return next()
        const indexPath = path.resolve(server.config.root, 'index.html')
        const html = await fs.readFile(indexPath, 'utf-8')
        const transformed = await server.transformIndexHtml(pathname, html)
        res.statusCode = 200
        res.setHeader('Content-Type', 'text/html')
        res.end(transformed)
      })
    },
  }
}

// https://vite.dev/config/
export default defineConfig({
  base: process.env.NODE_ENV === 'production' ? '/admin-static/' : '/',
  plugins: [spaDevFallback(), react()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  server: {
    proxy: {
      '/admin': {
        target: 'http://localhost:8001',
        changeOrigin: true,
      },
      '/v1': {
        target: 'http://localhost:8001',
        changeOrigin: true,
      },
      '/agent': {
        target: 'http://localhost:8002',
        changeOrigin: true,
      },
      '/mcp': {
        target: 'http://localhost:8001',
        changeOrigin: true,
      },
    },
  },
})
