import { defineConfig } from '@playwright/test'
const baseURL = 'http://127.0.0.1:4175'
export default defineConfig({
  testDir: './tests/e2e',
  use: { baseURL },
  webServer: {
    command: 'npm run dev -- --port 4175 --strictPort',
    url: baseURL,
    env: { ADMIN_SECRET_PATH: '/test-organizer' },
  },
  projects: [
    { name: 'desktop', use: { viewport: { width: 1440, height: 900 } } },
    {
      name: 'mobile',
      use: { viewport: { width: 375, height: 812 }, hasTouch: true, isMobile: true },
    },
  ],
})
