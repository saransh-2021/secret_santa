import { Buffer } from 'node:buffer'
import { test, expect } from '@playwright/test'
import { actions, routes, thankYouImagePath } from '../../src/app/router.js'
import { API_PREFIX } from '../../src/shared/api/client.js'

const event = {
  event_title: 'Secret Santa',
  budget_label: 'INR 500',
  dispatch_date_label: 'Dec 15',
  arrival_date_label: 'Dec 19',
  reveal_date_label: 'Dec 22',
}
const exchangeStages = [
  { stage: 'registration', label: 'Registration', state: 'completed' },
  { stage: 'matching', label: 'Match & Unwrap', state: 'completed' },
  { stage: 'dispatch', label: 'Send Gift', state: 'current' },
  { stage: 'delivery', label: 'Receive Gift', state: 'upcoming' },
  { stage: 'reveal_day', label: 'Reveal Day', state: 'upcoming' },
]
const portal = {
  event,
  exchange_stages: exchangeStages,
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

test('exchange stages stay connected on participant and signed-link pages', async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 })
  await page.route('**' + API_PREFIX + routes.home, (route) =>
    route.fulfill({ json: { ...portal, timeline: [] } }),
  )
  await page.route('**' + API_PREFIX + actions.reveal, (route) =>
    route.fulfill({
      json: {
        event,
        exchange_stages: exchangeStages,
        recipient: { name: 'Recipient', address: '221B Baker St' },
        dispatch_visible: true,
        dispatch_request: { arrival_date_label: 'Dec 21' },
        dispatched: null,
        receipt_visible: false,
        receipt_request: null,
        received: null,
        reveal_count: 1,
      },
    }),
  )
  await page.route('**' + API_PREFIX + routes.checkInEmail, (route) =>
    route.fulfill({ json: { event, exchange_stages: exchangeStages, purposes: [] } }),
  )

  await page.goto(routes.home)
  await expect(page.locator('section[aria-label="Exchange stages"]')).toHaveCount(0)

  await page.setViewportSize({ width: 1280, height: 900 })
  await page.goto(routes.home)
  const desktopLanding = await page.evaluate(() => ({
    innerWidth: window.innerWidth,
    publicSheetWidth: document.querySelector('.public-sheet')?.getBoundingClientRect().width ?? 0,
  }))
  if (desktopLanding.innerWidth >= 1280) {
    expect(desktopLanding.publicSheetWidth).toBeGreaterThanOrEqual(480)
    expect(desktopLanding.publicSheetWidth).toBeLessThanOrEqual(540)
  }

  await page.getByRole('combobox').selectOption('giver')
  await page.getByLabel('Private PIN').fill('test-only')
  await page.getByLabel('Private PIN').press('Enter')
  const unwrapButton = page.getByRole('button', { name: /unwrap/i })
  if ((await unwrapButton.count()) > 0) {
    await unwrapButton.click()
  }

  const rail = page.locator('section[aria-label="Exchange stages"]')
  await expect(rail).toBeVisible()
  expect(await rail.evaluate((section) => Boolean(section.closest('.public-sheet')))).toBe(true)
  const unlockedWidth = await page.evaluate(
    () => document.querySelector('.public-sheet')?.getBoundingClientRect().width ?? 0,
  )
  expect(unlockedWidth).toBeGreaterThanOrEqual(720)
  expect(unlockedWidth).toBeLessThanOrEqual(810)

  const stageLayout = await rail.locator('.exchange-stage-item').evaluateAll((items) =>
    items.map((item) => {
      const dot = item.querySelector('.exchange-stage-dot')
      return {
        label: item.querySelector('.exchange-stage-label')?.textContent?.trim() ?? '',
        connectors: [...item.querySelectorAll('.exchange-stage-line')].map(
          (line) => line.dataset.connector,
        ),
        dotAnimation: dot ? getComputedStyle(dot).animationName : 'none',
        dotCurrentClass: dot?.classList.contains('exchange-stage-dot-current') ?? false,
      }
    }),
  )
  expect(stageLayout.map(({ label }) => label)).toEqual([
    'Registration',
    'Match & Unwrap',
    'Send Gift',
    'Receive Gift',
    'Reveal Day',
  ])
  expect(stageLayout.map(({ connectors }) => connectors)).toEqual([
    ['solid', 'solid'],
    ['solid', 'solid'],
    ['solid', 'dashed'],
    ['dashed', 'dashed'],
    ['dashed', 'dashed'],
  ])
  expect(stageLayout.map(({ dotCurrentClass }) => dotCurrentClass)).toEqual([
    false,
    false,
    true,
    false,
    false,
  ])
  expect(stageLayout[2].dotAnimation).not.toBe('none')
  for (const stage of [stageLayout[0], stageLayout[1], stageLayout[3], stageLayout[4]]) {
    expect(stage.dotAnimation).toBe('none')
  }

  const checkInBand = await page.evaluate(() => {
    const info = document.querySelector('.check-in-info')?.getBoundingClientRect()
    const actions = document.querySelector('.check-in-actions')?.getBoundingClientRect()
    if (!info || !actions) return null
    const verticalOverlap = Math.max(info.top, actions.top) <= Math.min(info.bottom, actions.bottom)
    return {
      topDifference: Math.abs(info.top - actions.top),
      verticalOverlap,
    }
  })
  expect(checkInBand).not.toBeNull()
  expect(checkInBand.topDifference < 24 || checkInBand.verticalOverlap).toBe(true)
  await expect(page.getByRole('heading', { name: 'Gift dispatch check-in' })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Gift receipt check-in' })).toHaveCount(0)

  await page.setViewportSize({ width: 375, height: 812 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  )

  await page.goto(routes.checkInEmail + '#combined-token')
  await expect(page.locator('section[aria-label="Exchange stages"]')).toHaveCount(0)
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
const revealCases = [
  {
    name: 'repeat visit before dispatch opens',
    dispatchVisible: false,
    revealCount: 2,
    skipUnwrap: false,
  },
  {
    name: 'first reveal after dispatch opens',
    dispatchVisible: true,
    revealCount: 1,
    skipUnwrap: false,
  },
  {
    name: 'repeat visit after dispatch opens',
    dispatchVisible: true,
    revealCount: 2,
    skipUnwrap: true,
  },
]
for (const { name, dispatchVisible, revealCount, skipUnwrap } of revealCases) {
  test(`reveal with recorded dispatch request: ${name}`, async ({ page }) => {
    await page.route('**' + API_PREFIX + actions.reveal, (route) =>
      route.fulfill({
        json: {
          event,
          recipient: { name: 'Recipient', address: '221B Baker St' },
          dispatch_visible: dispatchVisible,
          dispatch_request: dispatchVisible ? { arrival_date_label: 'Dec 21' } : null,
          receipt_visible: false,
          receipt_request: null,
          reveal_count: revealCount,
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
    if (skipUnwrap) {
      await expect(unwrapButton).toHaveCount(0)
    } else {
      await expect(unwrapButton).toBeVisible()
      const parcelBox = await page.locator('.parcel').boundingBox()
      expect(parcelBox?.width).toBe(140)
      expect(parcelBox?.height).toBe(102)
      await expect(page.locator('.parcel > span')).toHaveCSS('height', '30px')
      await unwrapButton.press('Enter')
    }

    await expect(page.getByText('Recipient', { exact: true })).toBeVisible()
    if (!dispatchVisible) {
      await expect(page.getByRole('heading', { name: 'Gift dispatch check-in' })).toHaveCount(0)
      await expect(page.getByRole('heading', { name: 'Gift receipt check-in' })).toHaveCount(0)
      await expect(page.getByRole('heading', { name: 'Where to ship' })).toBeVisible()
      await expect(page.getByRole('button', { name: 'Copy address' })).toBeVisible()
    } else {
      await expect(page.getByText('Dec 21', { exact: true })).toBeVisible()
    }
    if (skipUnwrap) {
      await expect(page.getByRole('heading', { name: 'Where to ship' })).toBeVisible()
      await expect(page.getByRole('button', { name: 'Copy address' })).toBeVisible()
    }
    expect(await page.evaluate(() => localStorage.length + sessionStorage.length)).toBe(0)
    await page.reload()
    await expect(page.getByLabel('Private PIN')).toHaveValue('')
  })
}

test('Santa thank-you replaces dispatch and tears down cleanly', async ({ page }) => {
  const imageId = 'opaque_img_1'
  const jpeg = Buffer.from(
    '/9j/4AAQSkZJRgABAQEAYABgAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////2wBDAf//////////////////////////////////////////////////////////////////////////////////////wAARCAABAAEDASIAAhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAf/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oADAMBAAIQAxAAAAF//8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABBQJ//8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAgBAwEBPwF//8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAgBAgEBPwF//8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQAGPwJ//8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPyF//9oADAMBAAIAAwAAABD/xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oACAEDAQE/EH//xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oACAECAQE/EH//xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oACAEBAAE/EH//2Q==',
    'base64',
  )
  await page.addInitScript(() => {
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: async () => {} },
    })
    const originalRevokeObjectUrl = URL.revokeObjectURL.bind(URL)
    window.revokedThankYouUrls = []
    URL.revokeObjectURL = (url) => {
      window.revokedThankYouUrls.push(url)
      originalRevokeObjectUrl(url)
    }
  })
  await page.route('**' + API_PREFIX + actions.reveal, (route) =>
    route.fulfill({
      json: {
        event,
        recipient: {
          name: 'Recipient',
          address: '221B Baker St',
          email: 'recipient@example.com',
          interests: 'Books',
        },
        received: true,
        receipt_visible: true,
        receipt_request: { arrival_date_label: 'Dec 24' },
        dispatched: true,
        dispatch_visible: false,
        dispatch_request: null,
        thank_you_available: true,
        reveal_count: 2,
      },
    }),
  )
  await page.route('**' + API_PREFIX + actions.thankYouView, (route) =>
    route.fulfill({
      json: {
        event,
        recipient_name: 'Recipient',
        message: 'Loved the book!',
        image_ids: [imageId],
      },
    }),
  )
  await page.route('**' + API_PREFIX + thankYouImagePath(imageId), (route) =>
    route.fulfill({ body: jpeg, contentType: 'image/jpeg' }),
  )

  await page.goto(routes.home)
  await page.getByRole('combobox').selectOption('giver')
  await page.getByLabel('Private PIN').fill('test-only')
  await page.getByLabel('Private PIN').press('Enter')

  await expect(page.getByRole('heading', { name: 'Gift receipt check-in' })).toBeVisible()
  await expect(page.getByText('Received', { exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Gift dispatch check-in' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Received!' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Dispatched!' })).toHaveCount(0)
  await expect(page.locator('.check-in-stack')).toHaveAttribute('data-count', '2')
  await expect(page.getByRole('heading', { name: 'What they like' })).toBeVisible()
  await expect(page.getByText('Books', { exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Where to ship' })).toBeVisible()
  await expect(page.getByText('221B Baker St', { exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Thank-you from Recipient' })).toBeVisible()
  await expect(page.getByText('Loved the book!', { exact: true })).toBeVisible()
  const photo = page.getByRole('img', { name: 'Thank-you photo 1 from Recipient' })
  await expect(photo).toBeVisible()
  await expect(photo).toHaveAttribute('src', /^blob:/)
  const photoUrl = await photo.getAttribute('src')

  const copyAddress = page.getByRole('button', { name: 'Copy address' })
  const copyEmail = page.getByRole('button', { name: 'Copy email' })
  await expect(copyAddress).toBeVisible()
  await expect(copyEmail).toBeVisible()

  for (const copyButton of [copyAddress, copyEmail]) {
    const buttonRect = await copyButton.boundingBox()
    expect(buttonRect).not.toBeNull()
    expect(buttonRect.width).toBe(36)
    expect(buttonRect.height).toBe(36)
  }

  await copyAddress.click()
  await expect(page.getByRole('button', { name: 'Copied address' })).toBeVisible()
  await page.getByRole('button', { name: 'Hide match' }).click()
  await expect(page.getByLabel('Private PIN')).toBeVisible()
  await expect(page.getByLabel('Private PIN')).toHaveValue('')
  expect(await page.evaluate(() => localStorage.length + sessionStorage.length)).toBe(0)
  await expect
    .poll(() => page.evaluate((url) => window.revokedThankYouUrls.includes(url), photoUrl))
    .toBe(true)
})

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
  const receiptSection = page.locator('.receipt-section')
  const dispatchSection = page.locator('.dispatch-section')
  if ((await page.evaluate(() => window.innerWidth)) >= 1024) {
    const receiptRect = await receiptSection.boundingBox()
    const dispatchRect = await dispatchSection.boundingBox()
    expect(receiptRect).not.toBeNull()
    expect(dispatchRect).not.toBeNull()
    expect(receiptRect.x + receiptRect.width).toBeLessThanOrEqual(dispatchRect.x + 2)
    expect(Math.abs(receiptRect.y - dispatchRect.y)).toBeLessThan(8)
  }
  await receiptSection.getByRole('button', { name: 'Not yet' }).click()
  await expect.poll(() => submissions.length).toBe(1)
  expect(submissions[0]).toContain('name="check_in_purpose"')
  expect(submissions[0]).toContain('receipt')
  await expect(receiptSection.locator('.status-pill').filter({ hasText: 'Not yet' })).toBeVisible()
  await page.getByRole('button', { name: 'Dispatched!' }).click()
  const confirm = page.getByRole('dialog', { name: 'Confirm dispatch' })
  await confirm.getByRole('button', { name: 'Confirm dispatch' }).click()
  await expect.poll(() => submissions.length).toBe(2)
  await expect(dispatchSection.getByText('Dispatched', { exact: true })).toBeVisible()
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
