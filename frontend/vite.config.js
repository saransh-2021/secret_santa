import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import { paths } from './src/app/router.js'
import { pages, exportsByKind } from './src/features/organizer/routes.js'
const target = process.env.BACKEND_URL ?? 'http://127.0.0.1:8000'
const root = process.env.ADMIN_SECRET_PATH?.replace(/\/+$/, '')
const privatePaths = new Set(root ? Object.values(pages).map((suffix) => root + suffix) : [])
const upstream = { target, changeOrigin: false }
const proxy = { '/api/': upstream }
if (root)
  for (const suffix of ['/api', ...Object.values(exportsByKind)]) proxy[root + suffix] = upstream
export default defineConfig({
  appType: 'mpa',
  plugins: [
    react(),
    tailwindcss(),
    {
      name: 'portal-pages',
      transformIndexHtml(html, context) {
        const path = context.originalUrl?.split('?')[0]
        if (!root || !path || !privatePaths.has(path)) return html
        return [
          {
            tag: 'meta',
            attrs: { name: 'organizer-root', content: encodeURIComponent(root) },
            injectTo: 'head',
          },
        ]
      },
      configureServer(server) {
        server.middlewares.use((request, _response, next) => {
          const path = request.url?.split('?')[0]
          if (
            request.method === 'GET' &&
            path &&
            (paths.some((route) => route === path) || privatePaths.has(path))
          )
            request.url = '/index.html'
          next()
        })
      },
    },
  ],
  server: {
    headers: { 'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer' },
    proxy,
  },
})
