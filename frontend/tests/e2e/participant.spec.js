import { test, expect } from '@playwright/test'

const event = {
  event_title: 'Secret Santa',
  budget_label: 'INR 500',
  dispatch_date_label: 'Dec 15',
  reveal_date_label: 'Dec 22',
}
const portal = {
  event,
  participants: [{ giver_id: 'giver', name: 'johndoe' }],
  draw_ready: true,
  registration_open: true,
  registered_count: 1,
}
test.beforeEach(async ({ page }) => {
  await page.route(
    (url) => url.pathname.startsWith('/api/'),
    (route) => route.fulfill({ json: portal }),
  )
})
test('background snow falls without blocking controls and respects reduced motion', async ({
  page,
}) => {
  await page.goto('/')
  const snow = page.locator('.snow-layer')
  await expect(snow).toHaveAttribute('aria-hidden', 'true')
  await expect(snow).toHaveCSS('pointer-events', 'none')
  const bands = await snow.evaluate((layer) => {
    const height = layer.getBoundingClientRect().height
    const counts = [0, 0, 0]
    for (const flake of layer.children) {
      const animation = flake.getAnimations()[0]
      animation.pause()
      animation.currentTime = 0
      const center = flake.getBoundingClientRect().top + flake.getBoundingClientRect().height / 2
      const band = Math.floor((center / height) * counts.length)
      if (band >= 0 && band < counts.length) counts[band]++
      animation.play()
    }
    return counts
  })
  expect(Math.min(...bands)).toBeGreaterThanOrEqual(3)
  const flake = snow.locator('.snowflake').first()
  await expect(flake).toHaveCSS('animation-play-state', 'running')
  const transform = await flake.evaluate((node) => getComputedStyle(node).transform)
  await expect
    .poll(() => flake.evaluate((node) => getComputedStyle(node).transform))
    .not.toBe(transform)
  await expect(page.getByRole('combobox')).toBeVisible()
  await page.getByRole('combobox').selectOption('giver')
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await expect(snow).toBeHidden()
})
for (const visible of [false, true]) {
  test(`reveal with recorded dispatch request: ${visible}`, async ({ page }) => {
    await page.route('**/api/reveal', (route) =>
      route.fulfill({
        json: {
          event,
          recipient: { name: 'Recipient', address: 'Address' },
          dispatch_visible: visible,
          dispatch_request: visible ? { arrival_date_label: 'Dec 21' } : null,
          reveal_count: 2,
        },
      }),
    )
    await page.goto('/')
    await page.getByRole('combobox').selectOption('giver')
    await page.getByLabel('Private PIN').fill('test-only')
    await page.keyboard.press('Enter')
    await expect(page.getByRole('button', { name: /unwrap/i })).toBeVisible()
    await expect(page.getByText(/Dec 21/)).toHaveCount(visible ? 1 : 0)
    await page.getByRole('button', { name: /unwrap/i }).press('Enter')
    await expect(page.getByText('Recipient', { exact: true })).toBeVisible()
    expect(await page.evaluate(() => localStorage.length + sessionStorage.length)).toBe(0)
    await page.reload()
    await expect(page.getByLabel('Private PIN')).toHaveValue('')
  })
}
test('link preview requires confirmation and clears the fragment', async ({ page }) => {
  const submissions = []
  await page.route('**/api/dispatch-confirm', (route) => {
    submissions.push(route.request().postData() ?? '')
    return route.fulfill({ json: { event, choice: true, message: 'Check your answer' } })
  })
  await page.goto('/dispatch-confirm#test-link')
  await expect(page.getByRole('button', { name: /confirm dispatch/i })).toBeVisible()
  expect(page.url()).not.toContain('#')
  expect(submissions).toHaveLength(1)
  expect(submissions[0]).not.toContain('confirm=')
  await page.reload()
  await expect(page.getByRole('button', { name: /confirm dispatch/i })).toHaveCount(0)
})
test('PIN link is not consumed on load', async ({ page }) => {
  let posts = 0
  await page.route('**/api/recover-pin', (route) => {
    if (route.request().method() === 'POST') posts++
    return route.fulfill(
      posts ? { status: 403, json: { detail: 'Link expired' } } : { json: { event } },
    )
  })
  await page.goto('/recover-pin#test-link')
  const redeem = page.getByRole('button', { name: /recover pin/i })
  await expect(redeem).toBeVisible()
  expect(posts).toBe(0)
  expect(page.url()).not.toContain('#')
  await redeem.click()
  await expect(page.getByRole('alert')).toHaveText(/expired/)
  expect(posts).toBe(1)
})
test('deep links reload, back navigation and failure states', async ({ page }) => {
  for (const path of ['/register', '/forgot-pin', '/resend-dispatch']) {
    await page.goto(path)
    await page.reload()
    await expect(page.getByLabel(/email/i).first()).toBeVisible()
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  }
  await page.goto('/')
  await page.goBack()
  await expect(page.getByLabel(/email/i).first()).toBeVisible()
  await page.route('**/api/', (route) =>
    route.fulfill({ status: 503, json: { detail: 'Storage unavailable' } }),
  )
  await page.goto('/')
  await expect(page.getByRole('alert')).toHaveText(/Storage unavailable/)
})
