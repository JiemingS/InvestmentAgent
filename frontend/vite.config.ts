import { defineConfig } from 'vite'

const backendPort = Number(process.env.INVESTMENT_DEV_API_PORT ?? 8000)
if (!Number.isInteger(backendPort) || backendPort < 1024 || backendPort > 65535) {
  throw new Error('Invalid local backend port')
}

export default defineConfig({
  server: {
    proxy: {
      '/api': `http://127.0.0.1:${backendPort}`,
    },
  },
})
