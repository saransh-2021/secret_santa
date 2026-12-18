import { env } from 'node:process'
import { expect, test } from '@playwright/test'
import { paths, routes } from '../../src/app/router.js'
import { exportsByKind, pages } from '../../src/features/organizer/routes.js'
import { API_PREFIX } from '../../src/shared/api/client.js'

const assetPrefix = '/assets/'
const missingPath = '/deployment-smoke-missing'
const noRedirect = { maxRedirects: 0 }
const organizerPath = env.PORTAL_SMOKE_ORGANIZER_PATH
const deliveryPages = [routes.forgot, routes.resend]

async function openPage(page, path, apiPath) {
  const load = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === apiPath && response.request().method() === 'GET',
  )
  const [navigation, apiResponse] = await Promise.all([page.goto(path), load])
  expect(navigation?.status(), path).toBe(200)
  expect(navigation?.headers()['cache-control']).toContain('no-store')
  return apiResponse
}

test.beforeEach(async ({ request }) => {
  const health = await request.get('/health', noRedirect)
  expect(health.status(), 'Point PORTAL_SMOKE_URL at the test deployment').toBe(200)
  expect(health.headers()['content-type']).toContain('application/json')
  expect(await health.json()).toMatchObject({ status: 'ok', environment: 'test' })
})

test('public React pages and their built assets load through the proxy', async ({
  page,
  request,
}) => {
  for (const path of paths) {
    const apiResponse = await openPage(page, path, API_PREFIX + path)
    expect(new URL(page.url()).pathname).toBe(path)
    expect(apiResponse.headers()['content-type']).toContain('application/json')
    await expect(page.locator('#root')).not.toBeEmpty()
    await expect(page.getByText('Loading...', { exact: true })).toHaveCount(0)
    if (deliveryPages.includes(path) && apiResponse.status() === 503) {
      await expect(page.getByRole('alert')).toHaveText(/Email recovery is unavailable/)
    } else {
      expect(apiResponse.status(), path).toBe(200)
      if (path === routes.dispatch || path === routes.recover) {
        await expect(page.getByRole('alert')).toHaveText(
          'Open your original email link to continue.',
        )
      } else {
        await expect(page.getByRole('alert')).toHaveCount(0)
      }
    }
    await expect(page.locator('meta[name="organizer-root"]')).toHaveCount(0)
  }

  const script = page.locator(`script[type="module"][src^="${assetPrefix}"]`).first()
  await expect(script).toHaveCount(1)
  const asset = await request.get(await script.getAttribute('src'), noRedirect)
  expect(asset.status()).toBe(200)
  expect(asset.headers()['content-type']).toContain('javascript')
  expect(asset.headers()['cache-control']).toContain('immutable')
})

test('organizer deep links require sign-in and downloads require a session', async ({
  page,
  request,
}) => {
  test.skip(!organizerPath, 'Set PORTAL_SMOKE_ORGANIZER_PATH to the synthetic organizer path')
  expect(organizerPath).toMatch(/^\/(?:[A-Za-z0-9._~-]+\/)*[A-Za-z0-9._~-]+$/)
  expect(organizerPath.split('/')).not.toContain('..')
  expect(organizerPath.split('/')).not.toContain('.')

  for (const suffix of Object.values(pages)) {
    const apiResponse = await openPage(
      page,
      organizerPath + suffix,
      organizerPath + API_PREFIX + suffix,
    )
    if (suffix === pages.editor && apiResponse.status() === 404) {
      await expect(page.getByRole('alert')).toHaveText('Not Found')
    } else {
      expect(apiResponse.status(), suffix).toBe(401)
      await expect(page.getByRole('heading', { name: 'Organizer sign in' })).toBeVisible()
      expect(new URL(page.url()).pathname).toBe(organizerPath)
    }
  }

  const options = { ...noRedirect, headers: { Accept: 'application/json' } }
  for (const suffix of Object.values(exportsByKind)) {
    const response = await request.get(organizerPath + suffix, options)
    expect(response.status()).toBe(401)
    expect(response.headers()['content-type']).toContain('application/json')
  }
})

test('unknown pages, API routes and static files return 404', async ({ request }) => {
  const ping = await request.get('/ping', noRedirect)
  expect(ping.status()).toBe(200)
  expect(ping.headers()['content-type']).toContain('text/plain')

  for (const path of [missingPath, API_PREFIX + missingPath, `${assetPrefix}missing-smoke.js`]) {
    const response = await request.get(path, noRedirect)
    expect(response.status(), path).toBe(404)
  }
})
