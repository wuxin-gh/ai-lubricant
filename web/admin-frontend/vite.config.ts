import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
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
        target: 'http://localhost:8001',
        changeOrigin: true,
      },
    },
  },
})
