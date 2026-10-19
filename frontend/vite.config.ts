import react from '@vitejs/plugin-react'
import { defineConfig } from 'vitest/config'

// The dev server forwards /api to the FastAPI backend (scripts/serve.py), so the browser only
// ever talks to one origin. Override the target with API_TARGET if the backend runs elsewhere.
const apiTarget = process.env.API_TARGET ?? 'http://127.0.0.1:8000'

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      '/api': { target: apiTarget, changeOrigin: true },
    },
  },
  test: {
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
    restoreMocks: true,
  },
})
