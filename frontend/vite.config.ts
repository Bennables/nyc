import react from '@vitejs/plugin-react'
import { defineConfig, loadEnv } from 'vite'

export default defineConfig(({ mode }) => {
  // API_TARGET can come from the shell or from frontend/.env (see .env.example).
  const env = loadEnv(mode, process.cwd(), '')
  const apiTarget = env.API_TARGET ?? 'http://127.0.0.1:8000'

  return {
    plugins: [react()],
    worker: { format: 'es' },
    server: { proxy: { '/api': apiTarget } },
    preview: { proxy: { '/api': apiTarget } },
  }
})
