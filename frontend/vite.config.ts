import react from '@vitejs/plugin-react'
import { defineConfig, loadEnv } from 'vite'

export default defineConfig(({ mode }) => {
  // API_TARGET can come from the shell or from frontend/.env (see .env.example).
  const env = loadEnv(mode, process.cwd(), '')
  const apiTarget = env.API_TARGET ?? 'http://127.0.0.1:8000'

  return {
    plugins: [react()],
    worker: { format: 'es' },
    build: {
      // The map library chunk below is about 1.1 MB and loads lazily, so the default 500 kB warning is noise.
      chunkSizeWarningLimit: 1200,
      rolldownOptions: {
        output: {
          // Libraries change only when they are upgraded, so they get chunks of their own. A change
          // to the app's code then does not make browsers download them again. React has its own chunk
          // because the map library uses it: without that, the map chunk would import React from the
          // app's chunk and be renamed by every app change.
          codeSplitting: {
            groups: [
              { name: 'maplibre', test: /node_modules[\\/](maplibre-gl|react-map-gl)[\\/]/ },
              { name: 'react', test: /node_modules[\\/](react|react-dom|scheduler)[\\/]/ },
            ],
          },
        },
      },
    },
    server: { proxy: { '/api': apiTarget } },
    preview: { proxy: { '/api': apiTarget } },
  }
})
