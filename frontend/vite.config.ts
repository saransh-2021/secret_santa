import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { paths } from './src/app/router.ts'

const target = process.env.BACKEND_URL ?? 'http://127.0.0.1:8000'
export default defineConfig({
  appType: 'mpa',
  plugins: [
    react(),
    tailwindcss(),
    {
      name: 'portal-pages',
      configureServer(server) {
        server.middlewares.use((request, _response, next) => {
          const path = request.url?.split('?')[0]
          if (request.method === 'GET' && paths.some((route) => route === path))
            request.url = '/index.html'
          next()
        })
      },
    },
  ],
  server: {
    headers: { 'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer' },
    proxy: { '/api/': target },
  },
})
