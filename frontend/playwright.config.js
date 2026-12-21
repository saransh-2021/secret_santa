import { defineConfig } from '@playwright/test'
const deploymentTest = '**/deployment.spec.js'
const smokeUrl = process.env.PORTAL_SMOKE_URL
const port = Number(process.env.PLAYWRIGHT_PORT ?? 4175)
const baseURL = `http://127.0.0.1:${port}`
export default defineConfig({
  testDir: './tests/e2e',
  testMatch: smokeUrl ? deploymentTest : '**/*.spec.js',
  testIgnore: smokeUrl ? [] : deploymentTest,
  use: { baseURL: smokeUrl ?? baseURL },
  webServer: smokeUrl
    ? undefined
    : {
        command: `npm run dev -- --port ${port} --strictPort`,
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
