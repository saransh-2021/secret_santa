import { Buffer } from 'node:buffer'
import { test, expect } from '@playwright/test'
import { actions, routes } from '../../src/app/router.js'
import { API_PREFIX } from '../../src/shared/api/client.js'

const event = {
  event_title: 'Secret Santa',
  budget_label: 'INR 500',
  dispatch_date_label: 'Dec 15',
  arrival_date_label: 'Dec 19',
  reveal_date_label: 'Dec 22',
}
const portal = {
  event,
  participants: [{ giver_id: 'giver', name: 'johndoe' }],
  draw_ready: true,
  registration_open: true,
  registered_count: 1,
  event_timezone: 'Asia/Kolkata',
  registration_closes_at_utc: '2026-12-10T12:30:00Z',
  registration_closes_label: 'Dec 10th at 18:00 Asia/Kolkata',
  timeline: [
    {
      milestone: 'draw_at',
      label: 'Draw and invitations',
      scheduled_at_utc: '2026-12-10T12:30:00Z',
      state: 'completed',
    },
  ],
}
test.beforeEach(async ({ page }) => {
  await page.route(
    (url) => url.pathname.startsWith(API_PREFIX + '/'),
    (route) => route.fulfill({ json: portal }),
  )
  const game = { is_open: false, shown_santa: null, player: null, santa: null, board: null }
  await page.route('**' + API_PREFIX + actions.guessGameJoin, (route) =>
    route.fulfill({ json: { token: 'game-token', game } }),
  )
  await page.route('**' + API_PREFIX + actions.guessGameState, (route) =>
    route.fulfill({ json: game }),
  )
})
test('participant login shows event dates and the configured timeline', async ({ page }) => {
  await page.goto(routes.home)
  await expect(page.getByText('Arrive by')).toBeVisible()
  await expect(page.getByText('Dec 19')).toBeVisible()
  await expect(page.getByText(/Dec 10th at 18:00 Asia\/Kolkata/)).toBeVisible()
  await expect(page.getByText('Draw and invitations')).toBeVisible()
  await expect(page.getByText('Completed')).toBeVisible()
})

test('participant login offers one phase-aware resend action', async ({ page }) => {
  await page.goto(routes.home)
  await expect(page.getByRole('button', { name: 'Resend check-in email' })).toBeVisible()
  await expect(page.getByRole('button', { name: /resend dispatch email/i })).toHaveCount(0)
  await expect(page.getByRole('button', { name: /resend receipt email/i })).toHaveCount(0)
  await page.getByRole('button', { name: 'Resend check-in email' }).click()
  await expect(page.getByLabel('Registered email')).toBeVisible()
  await expect(page.getByLabel('Gift update')).toHaveCount(0)
  await expect(page.getByText(/we will send the check-in that needs your response/i)).toBeVisible()
})

test('background snow falls without blocking controls and respects reduced motion', async ({
  page,
}) => {
  await page.goto(routes.home)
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
    await page.route('**' + API_PREFIX + actions.reveal, (route) =>
      route.fulfill({
        json: {
          event,
          recipient: { name: 'Recipient', address: 'Address' },
          dispatch_visible: visible,
          dispatch_request: visible ? { arrival_date_label: 'Dec 21' } : null,
          receipt_visible: false,
          receipt_request: null,
          reveal_count: 2,
        },
      }),
    )
    await page.goto(routes.home)
    await page.getByRole('combobox').selectOption('giver')
    await page.getByLabel('Private PIN').fill('test-only')
    await page.getByRole('button', { name: 'Show PIN' }).click()
    await expect(page.getByLabel('Private PIN')).toHaveAttribute('type', 'text')
    await page.getByRole('button', { name: 'Hide PIN' }).click()
    await expect(page.getByLabel('Private PIN')).toHaveAttribute('type', 'password')
    await page.getByLabel('Private PIN').press('Enter')
    const unwrapButton = page.getByRole('button', { name: /unwrap/i })
    await expect(unwrapButton).toBeVisible()
    const parcelBox = await page.locator('.parcel').boundingBox()
    expect(parcelBox?.width).toBe(140)
    expect(parcelBox?.height).toBe(102)
    await expect(page.locator('.parcel > span')).toHaveCSS('height', '30px')
    await expect(page.getByText(/Dec 21/)).toHaveCount(visible ? 1 : 0)
    await unwrapButton.press('Enter')
    await expect(page.getByText('Recipient', { exact: true })).toBeVisible()
    expect(await page.evaluate(() => localStorage.length + sessionStorage.length)).toBe(0)
    await page.reload()
    await expect(page.getByLabel('Private PIN')).toHaveValue('')
  })
}
test('receipt panel submits optional text and two photos as one multipart finalization', async ({
  page,
}) => {
  const submissions = []
  await page.route('**' + API_PREFIX + actions.reveal, (route) =>
    route.fulfill({
      json: {
        event,
        recipient: { name: 'Recipient', address: 'Address' },
        dispatch_visible: false,
        dispatch_request: null,
        received: null,
        receipt_visible: true,
        receipt_request: { arrival_date_label: 'Dec 24' },
        reveal_count: 1,
      },
    }),
  )
  await page.route('**' + API_PREFIX + routes.checkInEmail, (route) => {
    submissions.push(route.request().postDataBuffer()?.toString() ?? '')
    return route.fulfill({ json: { message: 'Saved.', purposes: [] } })
  })
  await page.goto(routes.home)
  await page.getByRole('combobox').selectOption('giver')
  await page.getByLabel('Private PIN').fill('test-only')
  await page.getByLabel('Private PIN').press('Enter')
  await expect(page.getByRole('heading', { name: 'Gift receipt check-in' })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Gift dispatch check-in' })).toHaveCount(0)
  await page.getByRole('button', { name: 'Received!' }).click()
  const dialog = page.getByRole('dialog', { name: 'Thank your Secret Santa' })
  await expect(dialog.getByText(/cannot be edited/i)).toBeVisible()
  await dialog.getByLabel('Thank-you note (optional)').fill('Loved it!')
  await dialog.getByLabel('Add photos').setInputFiles([
    { name: 'one.png', mimeType: 'image/png', buffer: Buffer.from('one') },
    { name: 'two.jpg', mimeType: 'image/jpeg', buffer: Buffer.from('two') },
  ])
  await dialog.getByRole('button', { name: 'Submit thank-you' }).click()
  await expect.poll(() => submissions.length).toBe(1)
  expect(submissions[0]).toContain('name="check_in_purpose"')
  expect(submissions[0]).toContain('receipt')
  expect(submissions[0]).toContain('Loved it!')
  expect(submissions[0]).toContain('one.png')
  expect(submissions[0]).toContain('two.jpg')
  await expect(page.getByText('Received', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Received!' })).toHaveCount(0)
})

test('receipt and dispatch stay independent with receipt first and Not yet remains actionable', async ({
  page,
}) => {
  const submissions = []
  await page.route('**' + API_PREFIX + actions.reveal, (route) =>
    route.fulfill({
      json: {
        event,
        recipient: { name: 'Recipient', address: 'Address' },
        dispatch_visible: true,
        dispatch_request: { arrival_date_label: 'Dec 21' },
        dispatched: null,
        receipt_visible: true,
        receipt_request: { arrival_date_label: 'Dec 24' },
        received: null,
        reveal_count: 1,
      },
    }),
  )
  await page.route('**' + API_PREFIX + routes.checkInEmail, (route) => {
    submissions.push(route.request().postData() ?? '')
    return route.fulfill({ json: { message: 'Saved.', purposes: [] } })
  })
  await page.goto(routes.home)
  await page.getByRole('combobox').selectOption('giver')
  await page.getByLabel('Private PIN').fill('test-only')
  await page.getByLabel('Private PIN').press('Enter')
  const receipt = page.getByRole('heading', { name: 'Gift receipt check-in' })
  const dispatch = page.getByRole('heading', { name: 'Gift dispatch check-in' })
  await expect(receipt).toBeVisible()
  await expect(dispatch).toBeVisible()
  expect(
    await receipt.evaluate((node) =>
      Boolean(
        node.compareDocumentPosition(document.querySelector('.dispatch-section h3')) &
        Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ),
  ).toBe(true)
  const receiptSection = receipt.locator('..').locator('..')
  await receiptSection.getByRole('button', { name: 'Not yet' }).click()
  await expect.poll(() => submissions.length).toBe(1)
  expect(submissions[0]).toContain('name="check_in_purpose"')
  expect(submissions[0]).toContain('receipt')
  await expect(receiptSection.locator('.status-pill').filter({ hasText: 'Not yet' })).toBeVisible()
  await page.getByRole('button', { name: 'Dispatched!' }).click()
  const confirm = page.getByRole('dialog', { name: 'Confirm dispatch' })
  await confirm.getByRole('button', { name: 'Confirm dispatch' }).click()
  await expect.poll(() => submissions.length).toBe(2)
  await expect(
    dispatch.locator('..').locator('..').getByText('Dispatched', { exact: true }),
  ).toBeVisible()
  await expect(receipt).toBeVisible()
})

test('combined update link renders both stages and confirms dispatch independently', async ({
  page,
}) => {
  const submissions = []
  await page.route('**' + API_PREFIX + routes.checkInEmail, (route) => {
    submissions.push(route.request().postData() ?? '')
    return route.fulfill({
      json: {
        event,
        purposes: ['dispatch', 'receipt'],
        message: 'Choose the gift update to submit.',
      },
    })
  })
  await page.goto(routes.checkInEmail + '#combined-token')
  await expect(page.getByRole('heading', { name: 'Gift receipt check-in' })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Gift dispatch check-in' })).toBeVisible()
  await expect(page.getByLabel('Gift update')).toHaveCount(0)
  await page.getByRole('button', { name: 'Dispatched!' }).click()
  const confirm = page.getByRole('dialog', { name: 'Confirm dispatch' })
  await confirm.getByRole('button', { name: 'Confirm dispatch' }).click()
  await expect.poll(() => submissions.length).toBe(2)
  expect(submissions[1]).toContain('name="check_in_purpose"')
  expect(submissions[1]).toContain('dispatch')
  expect(submissions[1]).toContain('name="answer"')
  expect(submissions[1]).toContain('yes')
  expect(submissions[1]).toContain('name="confirm"')
})

test('completed participant stages keep status visible without caught-up messaging', async ({
  page,
}) => {
  await page.route('**' + API_PREFIX + actions.reveal, (route) =>
    route.fulfill({
      json: {
        event,
        recipient: { name: 'Recipient', address: 'Address' },
        dispatch_visible: true,
        dispatch_request: { arrival_date_label: 'Dec 21' },
        dispatched: true,
        receipt_visible: true,
        receipt_request: { arrival_date_label: 'Dec 24' },
        received: true,
        reveal_count: 1,
      },
    }),
  )
  await page.goto(routes.home)
  await page.getByRole('combobox').selectOption('giver')
  await page.getByLabel('Private PIN').fill('test-only')
  await page.getByLabel('Private PIN').press('Enter')
  await expect(page.getByText(/all caught up/i)).toHaveCount(0)
  await expect(page.getByText('Received', { exact: true })).toBeVisible()
  await expect(page.getByText('Dispatched', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Received!' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Dispatched!' })).toHaveCount(0)
})

test('expired combined update link renews without requesting an email', async ({ page }) => {
  let renewal = ''
  await page.route('**' + API_PREFIX + routes.checkInEmail, (route) => {
    renewal = route.request().postData() ?? ''
    if (renewal.includes('name="resend"')) {
      return route.fulfill({ json: { message: 'A fresh gift update link is on its way.' } })
    }
    return route.fulfill({
      status: 410,
      json: { detail: 'This link has expired.', renewable: true },
    })
  })
  await page.goto(routes.checkInEmail + '#expired-combined-token')
  await expect(page.getByRole('button', { name: 'Renew link' })).toBeVisible()
  await expect(page.getByLabel('Registered email')).toHaveCount(0)
  await page.getByRole('button', { name: 'Renew link' }).click()
  await expect.poll(() => renewal).toContain('name="resend"')
  expect(renewal).toContain('expired-combined-token')
  expect(renewal).not.toContain('name="email"')
})

test('receipt email preview requires confirmation and clears the fragment', async ({ page }) => {
  const submissions = []
  await page.route('**' + API_PREFIX + routes.receipt, (route) => {
    submissions.push(route.request().postData() ?? '')
    return route.fulfill({ json: { event, choice: false, message: 'Check your answer' } })
  })
  await page.goto(routes.receipt + '#test-receipt-link')
  await expect(page.getByRole('button', { name: /confirm not yet/i })).toBeVisible()
  expect(page.url()).not.toContain('#')
  expect(submissions).toHaveLength(1)
  expect(submissions[0]).toContain('receipt_token=test-receipt-link')
  expect(submissions[0]).not.toContain('confirm=')
})

test('link preview requires confirmation and clears the fragment', async ({ page }) => {
  const submissions = []
  await page.route('**' + API_PREFIX + routes.dispatch, (route) => {
    submissions.push(route.request().postData() ?? '')
    return route.fulfill({ json: { event, choice: true, message: 'Check your answer' } })
  })
  await page.goto(routes.dispatch + '#test-link')
  await expect(page.getByRole('button', { name: /confirm dispatch/i })).toBeVisible()
  expect(page.url()).not.toContain('#')
  expect(submissions).toHaveLength(1)
  expect(submissions[0]).not.toContain('confirm=')
  await page.reload()
  await expect(page.getByRole('button', { name: /confirm dispatch/i })).toHaveCount(0)
})
test('PIN link is not consumed on load', async ({ page }) => {
  let posts = 0
  await page.route('**' + API_PREFIX + routes.recover, (route) => {
    if (route.request().method() === 'POST') posts++
    return route.fulfill(
      posts ? { status: 403, json: { detail: 'Link expired' } } : { json: { event } },
    )
  })
  await page.goto(routes.recover + '#test-link')
  const redeem = page.getByRole('button', { name: /recover pin/i })
  await expect(redeem).toBeVisible()
  expect(posts).toBe(0)
  expect(page.url()).not.toContain('#')
  await redeem.click()
  await expect(page.getByRole('alert')).toHaveText(/expired/)
  expect(posts).toBe(1)
})
test('deep links reload, back navigation and failure states', async ({ page }) => {
  for (const path of [routes.register, routes.forgot, routes.resendCheckIn]) {
    await page.goto(path)
    await page.reload()
    await expect(page.getByLabel(/email/i).first()).toBeVisible()
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  }
  await page.goto(routes.home)
  await page.goBack()
  await expect(page.getByLabel(/email/i).first()).toBeVisible()
  await page.route('**' + API_PREFIX + routes.home, (route) =>
    route.fulfill({ status: 503, json: { detail: 'Storage unavailable' } }),
  )
  await page.goto(routes.home)
  await expect(page.getByRole('alert')).toHaveText(/Storage unavailable/)
})
test('client-side navigation reuses loaded portal state and prefetches links on hover', async ({
  page,
}) => {
  let portalReads = 0
  let forgotReads = 0
  let drawReady = false
  await page.route(
    (url) => url.pathname.startsWith(API_PREFIX + '/'),
    (route) => {
      const pathname = new URL(route.request().url()).pathname
      if (pathname === API_PREFIX + routes.home || pathname === API_PREFIX + routes.register) {
        portalReads++
        return route.fulfill({
          json: { ...portal, draw_ready: drawReady, registration_open: true },
        })
      }
      if (pathname === API_PREFIX + routes.forgot) {
        forgotReads++
        return route.fulfill({ json: { event, message: '' } })
      }
      return route.fulfill({ json: portal })
    },
  )
  await page.goto(routes.home)
  await expect(page.getByRole('button', { name: /join the exchange/i })).toBeVisible()
  expect(portalReads).toBe(1)
  await page.getByRole('button', { name: /join the exchange/i }).click()
  await expect(page.getByRole('heading', { name: 'Join the exchange' })).toBeVisible()
  await expect(page.getByText('Loading...', { exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: 'Back to portal' }).click()
  await expect(page.getByRole('button', { name: /join the exchange/i })).toBeVisible()
  expect(portalReads).toBe(1)

  drawReady = true
  await page.reload()
  await expect(page.getByRole('button', { name: 'Forgot PIN?' })).toBeVisible()
  await page.getByRole('button', { name: 'Forgot PIN?' }).focus()
  await expect.poll(() => forgotReads).toBe(1)
  await page.getByRole('button', { name: 'Forgot PIN?' }).click()
  await expect(page.getByRole('heading', { name: 'Send PIN recovery link' })).toBeVisible()
  expect(forgotReads).toBe(1)

  await page.route('**' + API_PREFIX + routes.register, (route) =>
    route.fulfill({
      json: { ...portal, draw_ready: true, registration_open: false, registered_count: 5 },
    }),
  )
  await page.goto(routes.register)
  await expect(page.getByRole('heading', { name: 'Registration is closed' })).toBeVisible()
  await expect(page.getByText('5 participants in the active draw.')).toBeVisible()
})
test('the previous page stays visible with a progress bar until the next page loads', async ({
  page,
}) => {
  let release
  const gate = new Promise((resolve) => (release = resolve))
  await page.route('**' + API_PREFIX + routes.forgot, async (route) => {
    await gate
    await route.fulfill({ json: { event, message: '' } })
  })
  await page.goto(routes.home)
  const previous = page.getByText('Your secret match')
  await expect(previous).toBeVisible()
  await page.getByRole('button', { name: 'Forgot PIN?' }).click()
  await expect(page.getByRole('progressbar', { name: 'Loading page' })).toBeAttached()
  await expect(previous).toBeVisible()
  await expect(page.locator('[inert]')).toHaveCount(1)
  await expect(page.getByText('Loading...', { exact: true })).toHaveCount(0)
  release()
  await expect(page.getByRole('heading', { name: 'Send PIN recovery link' })).toBeVisible()
  await expect(page.getByRole('progressbar')).toHaveCount(0)
  await expect(page.locator('[inert]')).toHaveCount(0)
})
