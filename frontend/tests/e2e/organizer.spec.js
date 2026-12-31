import { Buffer } from 'node:buffer'
import { test, expect } from '@playwright/test'
import { routes } from '../../src/app/router.js'
import { actions, exportsByKind, pages } from '../../src/features/organizer/routes.js'
import { API_PREFIX } from '../../src/shared/api/client.js'

const root = '/test-organizer'
const api = root + API_PREFIX

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    class StaticEventSource {
      addEventListener() {}
      removeEventListener() {}
      close() {}
    }
    window.EventSource = StaticEventSource
  })
})
const entries = Array.from({ length: 3 }, (_, index) => ({
  giver_id: `id${index}`,
  giver_name: `Member ${index}`,
  status: 'PENDING',
  dispatched: null,
  dispatched_at: null,
  received: index === 0 ? true : index === 1 ? false : null,
  received_at: null,
  reveal_count: 0,
}))
const rows = entries.map((entry, index) => ({
  giver: entry.giver_name,
  giver_id: entry.giver_id,
  recipient: `Match ${index}`,
  recipient_email: `match${index}@example.com`,
  eligible: true,
}))
const exchangeStages = [
  { stage: 'registration', label: 'Registration', state: 'completed' },
  { stage: 'matching', label: 'Match & Unwrap', state: 'completed' },
  { stage: 'dispatch', label: 'Send Gift', state: 'current' },
  { stage: 'delivery', label: 'Receive Gift', state: 'upcoming' },
  { stage: 'reveal_day', label: 'Reveal Day', state: 'upcoming' },
]
const settings = {
  environment: 'test',
  event: { event_title: 'Secret Santa' },
  exchange_stages: exchangeStages,
  expected_updated_at: '2026-12-20T12:00:00+00:00',
  submissions: { [actions.settings]: 'settings-token' },
  automation_milestone_labels: {
    draw_at: 'Draw and invitations',
    reveal_reminder_at: 'Reveal reminder',
    direct_reveal_at: 'Direct reveal fallback',
    dispatch_request_at: 'Dispatch request',
    dispatch_reminder_at: 'Dispatch reminder',
    receipt_request_at: 'Receipt request',
    receipt_reminder_at: 'Receipt reminder',
    reveal_day_at: 'Reveal Day announcement',
    thank_you_at: 'Closing thank-you',
  },
  settings: {
    email_worker_poll_seconds: { value: 60, default: 60, is_default: true },
    event_name: { value: 'Secret Santa', default: 'Secret Santa', is_default: true },
    event_budget: { value: '500', default: '500', is_default: true },
    event_currency: { value: 'INR', default: 'INR', is_default: true },
    dispatch_date: { value: null, default: null, is_default: true },
    arrival_date: { value: null, default: null, is_default: true },
    reveal_date: { value: null, default: null, is_default: true },
    automation_enabled: { value: false, default: false, is_default: true },
    event_timezone: { value: 'UTC', default: 'UTC', is_default: true },
    draw_at: { value: null, default: null, is_default: true },
    reveal_reminder_at: { value: null, default: null, is_default: true },
    direct_reveal_at: { value: null, default: null, is_default: true },
    dispatch_request_at: { value: null, default: null, is_default: true },
    dispatch_reminder_at: { value: null, default: null, is_default: true },
    receipt_request_at: { value: null, default: null, is_default: true },
    receipt_reminder_at: { value: null, default: null, is_default: true },
    reveal_day_at: { value: null, default: null, is_default: true },
    thank_you_at: { value: null, default: null, is_default: true },
    dispatch_email_max_age_seconds: {
      value: 604800,
      default: 604800,
      is_default: true,
    },
    receipt_email_max_age_seconds: {
      value: 604800,
      default: 604800,
      is_default: true,
    },
    receipt_min_dispatched_percent: { value: 30, default: 30, is_default: true },
    pin_recovery_minutes: { value: 60, default: 60, is_default: true },
    recovery_email_cooldown_seconds: { value: 300, default: 300, is_default: true },
    recovery_ip_max_requests: { value: 10, default: 10, is_default: true },
  },
}
const overview = {
  event: { event_title: 'Secret Santa' },
  exchange_stages: exchangeStages,
  draw_id: 'sample',
  integrity_ok: true,
  entries,
  registrations: ['johndoe'],
  registration_open: true,
  relay: true,
  email_provider: 'apps_script',
  delivery_mode: 'webhook',
  provider_label: 'Send via Apps Script',
  provider_ready: true,
  provider_note: null,
  worker_checked_at: null,
  worker_stale: false,
  automation_enabled: true,
  event_timezone: 'Asia/Kolkata',
  campaign_labels: {
    invites: 'Invitations',
    reminders: 'Pending reminders',
    dispatch_request: 'Dispatch requests',
    dispatch_reminders: 'Dispatch reminders',
    receipt_request: 'Receipt requests',
    receipt_reminders: 'Receipt reminders',
    unrevealed_fallback: 'Direct reveals',
    reveal_day: 'Reveal Day announcement',
    event_thank_you: 'Closing thank-you',
  },
  automation_timeline: [
    {
      milestone: 'draw_at',
      label: 'Draw and invitations',
      scheduled_at_utc: '2026-12-10T12:30:00Z',
      state: 'completed',
    },
    {
      milestone: 'reveal_reminder_at',
      label: 'Reveal reminder',
      scheduled_at_utc: '2026-12-21T12:30:00Z',
      state: 'active',
    },
  ],
  queue_enabled: false,
  queue: null,
  counts: {
    pending_count: 3,
    dispatched_yes_count: 0,
    received_yes_count: 1,
    received_no_count: 1,
    not_received_count: 2,
  },
  receipt_min_dispatched_percent: 30,
  receipt_required_dispatched: 1,
  submissions: {
    [actions.toggle]: 'toggle',
    [actions.upload]: 'upload',
    [actions.email]: 'email',
    [actions.reset]: 'reset',
    [actions.manual]: 'manual',
    [actions.checkInStatus]: 'check-in-status',
  },
  deliveries: {
    invites: {
      sent: ['id1'],
      failed: ['id0'],
      recorded_at: 'latest',
      queued_count: 0,
      sending_count: 0,
      skipped_count: 0,
    },
  },
}
async function setup(page, overrides = {}) {
  const calls = []
  const settingsSnapshot = structuredClone(settings)
  let open = true
  await page.route(
    (url) => url.pathname.startsWith(api),
    async (route) => {
      const request = route.request()
      const suffix = new URL(request.url()).pathname.slice(api.length)
      if (request.method() === 'POST') {
        calls.push(suffix)
        expect(request.headers()['x-requested-with']).toBe('XMLHttpRequest')
        if (suffix === actions.toggle) open = !open
        if (suffix === actions.settings) {
          const resetting = request.postData()?.includes('name="reset_name"')
          settingsSnapshot.settings.event_name = resetting
            ? { value: 'Secret Santa', default: 'Secret Santa', is_default: true }
            : { value: 'Winter Exchange', default: 'Secret Santa', is_default: false }
        }
        if (suffix === pages.editor && !request.postData()?.includes('confirmation'))
          return route.fulfill({
            json: {
              changes: rows.map((row) => [row, 'New match']),
              confirmation: 'reviewed',
              only_option: false,
            },
          })
        return route.fulfill({
          json: {
            destination:
              root +
              (suffix === actions.toggle
                ? pages.setup
                : [actions.email, actions.review].includes(suffix)
                  ? pages.email
                  : [actions.manual, actions.reset].includes(suffix)
                    ? pages.actions
                    : suffix === actions.settings
                      ? pages.settings
                      : suffix === actions.checkInStatus
                        ? request.postData()?.includes('name="return_to"\r\n\r\nactivity')
                          ? pages.activity
                          : pages.actions
                        : pages.overview),
          },
        })
      }
      if (suffix === pages.editor) return route.fulfill({ json: { rows, changes: [] } })
      if (suffix === pages.board)
        return route.fulfill({
          json: overrides.board ?? { locked: false, pairs: rows, draw_ready: true },
        })
      if (suffix === pages.settings) return route.fulfill({ json: settingsSnapshot })
      return route.fulfill({ json: { ...overview, ...overrides, registration_open: open } })
    },
  )
  return calls
}
test('settings tab saves changed values and restores selected defaults', async ({ page }) => {
  await setup(page)
  await page.goto(root)
  await page.getByRole('button', { name: 'Settings', exact: true }).click()
  await expect(page.getByRole('form', { name: 'Settings configuration' })).toBeVisible()
  await expect(page.getByLabel('Arrive-by date')).toBeVisible()
  await expect(page.getByLabel('Automated lifecycle')).toBeVisible()
  await expect(page.getByLabel('Draw and invitations')).toHaveAttribute('type', 'datetime-local')
  await page.getByRole('textbox', { name: 'Event name', exact: true }).fill('Winter Exchange')
  const save = page.waitForRequest('**' + api + actions.settings)
  await page.getByRole('button', { name: 'Save settings' }).click()
  expect((await save).postData()).toContain('name="event_name"\r\n\r\nWinter Exchange')
  await expect(page.getByRole('form', { name: 'Settings configuration' })).toBeVisible()

  await page.getByRole('button', { name: 'Restore defaults' }).click()
  await expect(page.getByRole('checkbox', { name: 'Restore Event name' })).toBeVisible()
  await expect(page.locator('.organizer-reset-current').first()).toBeVisible()
  await expect(page.locator('.organizer-reset-default').first()).toBeVisible()
  await page.getByRole('checkbox', { name: 'Restore Event name' }).check()
  await page.getByRole('button', { name: 'Restore selected' }).click()
  const reset = page.waitForRequest('**' + api + actions.settings)
  await page.getByRole('button', { name: 'Save settings' }).click()
  expect((await reset).postData()).toContain('name="reset_name"\r\n\r\nevent_name')
})

test('settings stale conflict stays on the tab and mobile form has no horizontal overflow', async ({
  page,
}) => {
  await setup(page)
  await page.route('**' + api + actions.settings, (route) => {
    if (route.request().method() === 'POST')
      return route.fulfill({
        status: 409,
        json: { detail: 'Settings changed. Refresh before trying again.' },
      })
    return route.fallback()
  })
  await page.setViewportSize({ width: 375, height: 812 })
  await page.goto(root + pages.settings)
  await page.getByRole('textbox', { name: 'Event name', exact: true }).fill('Winter Exchange')
  await page.getByRole('button', { name: 'Save settings' }).click()
  await expect(page.getByRole('alert')).toHaveText(/Refresh before trying again/)
  expect(page.url()).toContain(pages.settings)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  )
})

test('exchange stages and organizer navigation stay stable at desktop and mobile widths', async ({
  page,
}) => {
  await setup(page, {
    automation_enabled: false,
    automation_timeline: [],
  })
  await page.setViewportSize({ width: 1280, height: 900 })
  await page.goto(root)

  const rail = page.locator('section[aria-label="Exchange stages"]')
  await expect(rail).toBeVisible()
  const stageLayout = await rail.locator('.exchange-stage-item').evaluateAll((items) =>
    items.map((item) => {
      const dot = item.querySelector('.exchange-stage-dot')
      return {
        stage: item.dataset.stage,
        state: item.dataset.state,
        label: item.querySelector('.exchange-stage-label')?.textContent?.trim() ?? '',
        ariaCurrent: item.getAttribute('aria-current'),
        connectors: [...item.querySelectorAll('.exchange-stage-line')].map(
          (line) => line.dataset.connector,
        ),
        dotAnimation: dot ? getComputedStyle(dot).animationName : 'none',
        dotCurrentClass: dot?.classList.contains('exchange-stage-dot-current') ?? false,
      }
    }),
  )

  expect(stageLayout.map(({ stage }) => stage)).toEqual([
    'registration',
    'matching',
    'dispatch',
    'delivery',
    'reveal_day',
  ])
  expect(stageLayout.map(({ label }) => label)).toEqual([
    'Registration',
    'Match & Unwrap',
    'Send Gift',
    'Receive Gift',
    'Reveal Day',
  ])
  expect(stageLayout.map(({ state }) => state)).toEqual([
    'completed',
    'completed',
    'current',
    'upcoming',
    'upcoming',
  ])
  expect(stageLayout[2].ariaCurrent).toBe('step')
  expect(stageLayout.map(({ connectors }) => connectors)).toEqual([
    ['solid', 'solid'],
    ['solid', 'solid'],
    ['solid', 'dashed'],
    ['dashed', 'dashed'],
    ['dashed', 'dashed'],
  ])

  const railGeometry = await rail.evaluate((section) => {
    const railElement = section.querySelector('.exchange-stage-rail')
    const items = [...railElement.querySelectorAll('.exchange-stage-item')]
    const firstConnector = items[0].querySelector('.exchange-stage-line-before')
    const lastConnector = items.at(-1).querySelector('.exchange-stage-line-after')
    const railRect = railElement.getBoundingClientRect()
    const firstRect = firstConnector.getBoundingClientRect()
    const lastRect = lastConnector.getBoundingClientRect()

    return {
      railLeft: railRect.left,
      railRight: railRect.right,
      firstLeft: firstRect.left,
      firstWidth: firstRect.width,
      lastRight: lastRect.right,
      lastWidth: lastRect.width,
    }
  })
  expect(Math.abs(railGeometry.firstLeft - railGeometry.railLeft)).toBeLessThanOrEqual(2)
  expect(Math.abs(railGeometry.lastRight - railGeometry.railRight)).toBeLessThanOrEqual(2)
  expect(Math.abs(railGeometry.firstWidth - railGeometry.lastWidth)).toBeLessThanOrEqual(2)

  expect(stageLayout[2].dotCurrentClass).toBe(true)
  expect(stageLayout[2].dotAnimation).not.toBe('none')
  for (const stage of [stageLayout[0], stageLayout[1], stageLayout[3], stageLayout[4]]) {
    expect(stage.dotCurrentClass).toBe(false)
    expect(stage.dotAnimation).toBe('none')
  }

  const desktopLayout = await page.evaluate(() => {
    const toolbar = document.querySelector('.organizer-toolbar')
    const nav = document.querySelector('.organizer-nav')
    const utility = document.querySelector('.organizer-utility-bar')
    const toolbarRect = toolbar.getBoundingClientRect()
    const toolbarStyle = getComputedStyle(toolbar)
    const toolbarInnerWidth =
      toolbarRect.width -
      parseFloat(toolbarStyle.paddingLeft) -
      parseFloat(toolbarStyle.paddingRight)
    const navRect = nav.getBoundingClientRect()
    const navButtons = [...nav.querySelectorAll('button')].map((button) =>
      button.getBoundingClientRect(),
    )
    const utilityButtons = utility
      ? [...utility.querySelectorAll('button')].map((button) => button.getBoundingClientRect())
      : []

    const hasOverlap = (rects) =>
      rects.some((left, index) =>
        rects
          .slice(index + 1)
          .some(
            (right) =>
              left.left < right.right &&
              left.right > right.left &&
              left.top < right.bottom &&
              left.bottom > right.top,
          ),
      )

    return {
      toolbarInnerWidth,
      navWidth: navRect.width,
      navButtonWidths: navButtons.map((rect) => rect.width),
      utilityOverlap: hasOverlap(utilityButtons),
      navOverlap: hasOverlap(navButtons),
    }
  })
  expect(Math.abs(desktopLayout.navWidth - desktopLayout.toolbarInnerWidth)).toBeLessThanOrEqual(2)
  expect(
    Math.max(...desktopLayout.navButtonWidths) - Math.min(...desktopLayout.navButtonWidths),
  ).toBeLessThanOrEqual(2)
  expect(desktopLayout.utilityOverlap).toBe(false)
  expect(desktopLayout.navOverlap).toBe(false)

  await page.setViewportSize({ width: 375, height: 812 })
  const mobileLayout = await page.evaluate(() => {
    const nav = document.querySelector('.organizer-nav')
    const utility = document.querySelector('.organizer-utility-bar')
    const navButtons = [...nav.querySelectorAll('button')].map((button) =>
      button.getBoundingClientRect(),
    )
    const utilityButtons = utility
      ? [...utility.querySelectorAll('button')].map((button) => button.getBoundingClientRect())
      : []

    const hasOverlap = (rects) =>
      rects.some((left, index) =>
        rects
          .slice(index + 1)
          .some(
            (right) =>
              left.left < right.right &&
              left.right > right.left &&
              left.top < right.bottom &&
              left.bottom > right.top,
          ),
      )

    return {
      overflow: document.documentElement.scrollWidth > window.innerWidth,
      gridColumns: getComputedStyle(nav).gridTemplateColumns,
      navButtonWidths: navButtons.map((rect) => rect.width),
      utilityOverlap: hasOverlap(utilityButtons),
      navOverlap: hasOverlap(navButtons),
    }
  })

  expect(mobileLayout.overflow).toBe(false)
  const mobileGridTracks = mobileLayout.gridColumns
    .split(/\s+/)
    .map((track) => parseFloat(track))
    .filter((width) => Number.isFinite(width))
  expect(mobileGridTracks).toHaveLength(2)
  expect(Math.abs(mobileGridTracks[0] - mobileGridTracks[1])).toBeLessThanOrEqual(2)
  expect(
    Math.max(...mobileLayout.navButtonWidths) - Math.min(...mobileLayout.navButtonWidths),
  ).toBeLessThanOrEqual(2)
  expect(mobileLayout.utilityOverlap).toBe(false)
  expect(mobileLayout.navOverlap).toBe(false)
})

test('setup keeps preview separate and submissions refresh safely', async ({ page, context }) => {
  const calls = await setup(page)
  await page.goto(root + pages.setup)
  await context.grantPermissions(['clipboard-read', 'clipboard-write'])
  await page.getByRole('button', { name: 'Copy registration link' }).click()
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(
    new URL(routes.register, page.url()).href,
  )
  const preview = context.waitForEvent('page')
  await page.getByRole('link', { name: /preview registration/i }).click()
  await (await preview).close()
  expect(page.url()).toContain(pages.setup)
  expect(calls).toHaveLength(0)
  await page.getByRole('button', { name: 'Close registration' }).click()
  await expect(page.getByRole('button', { name: 'Open registration' })).toBeVisible()
  await page.reload()
  await page.getByRole('button', { name: 'Open registration' }).click()
  await expect(page.getByRole('button', { name: 'Close registration' })).toBeVisible()
  expect(calls).toHaveLength(2)
  await page
    .getByLabel('Participant file')
    .setInputFiles({ name: 'sample.csv', mimeType: 'text/csv', buffer: Buffer.from('Name') })
  await page.getByRole('button', { name: 'Initialize from file' }).click()
  await expect(page.getByText('Draw integrity')).toBeVisible()
  expect(calls.at(-1)).toBe(actions.upload)
})
test('overview stays concise and Activity exposes detailed receipt exports', async ({ page }) => {
  await setup(page, {
    deliveries: {
      dispatch_request: { sent: ['id0'], failed: [], recorded_at: 'dispatch' },
      receipt_request: { sent: ['id0'], failed: [], recorded_at: 'receipt' },
    },
  })
  let downloaded = 0
  await page.route('**' + root + exportsByKind.receipt, (route) => {
    downloaded++
    return route.fulfill({
      headers: { 'Content-Disposition': 'attachment; filename="unreceived_sample.xlsx"' },
      body: 'fixture',
    })
  })
  await page.goto(root)
  await expect(page.getByRole('heading', { name: 'Draw overview' })).toBeVisible()
  await expect(page.getByRole('table')).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Unreceived' })).toHaveCount(0)

  await page.getByRole('button', { name: 'Activity', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Participant activity' })).toBeVisible()
  await expect(page.getByRole('columnheader', { name: 'Received' })).toBeVisible()
  await expect(page.getByText('Received', { exact: true }).first()).toBeVisible()
  const download = page.waitForEvent('download')
  await page.getByRole('button', { name: 'Unreceived', exact: true }).click()
  await download
  expect(downloaded).toBe(1)

  await page.getByRole('button', { name: 'Choose participant export' }).click()
  await expect(page.getByRole('menuitem', { name: 'Unrevealed' })).toBeVisible()
  await expect(page.getByRole('menuitem', { name: 'Undispatched' })).toBeVisible()
  await expect(page.getByRole('menuitem', { name: 'Unreceived' })).toBeVisible()
  await expect(page.getByRole('menuitem').allTextContents()).resolves.toEqual([
    'Unreceived',
    'Undispatched',
    'Unrevealed',
  ])
})

test('manual check-in editors save from Activity and Actions without mobile overflow', async ({
  page,
}) => {
  await setup(page)
  await page.goto(root + pages.activity)

  await page.getByRole('button', { name: 'Edit dispatched status for id0' }).click()
  await page.getByRole('combobox', { name: 'Dispatched status for id0' }).selectOption('yes')
  const activityRequest = page.waitForRequest('**' + api + actions.checkInStatus)
  await page.getByRole('button', { name: 'Save dispatched status for id0' }).click()
  const activityPost = (await activityRequest).postData()
  expect(activityPost).toContain('name="draw_id"')
  expect(activityPost).toContain('name="giver_id"\r\n\r\nid0')
  expect(activityPost).toContain('name="purpose"\r\n\r\ndispatch')
  expect(activityPost).toContain('name="status_value"\r\n\r\nyes')
  expect(activityPost).toContain('name="return_to"\r\n\r\nactivity')

  await page.goto(root + pages.actions)
  await page.getByLabel('Participant for check-in status').selectOption('id1')
  await page.getByLabel('Check-in purpose').selectOption('receipt')
  await page.getByLabel('New check-in status').selectOption('yes')
  const actionsRequest = page.waitForRequest('**' + api + actions.checkInStatus)
  await page.getByRole('button', { name: 'Save check-in status' }).click()
  const actionsPost = (await actionsRequest).postData()
  expect(actionsPost).toContain('name="giver_id"\r\n\r\nid1')
  expect(actionsPost).toContain('name="purpose"\r\n\r\nreceipt')
  expect(actionsPost).toContain('name="status_value"\r\n\r\nyes')
  expect(actionsPost).toContain('name="return_to"\r\n\r\nactions')

  await page.setViewportSize({ width: 375, height: 812 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(
    true,
  )
})

test('manual check-in conflict stays on the current page', async ({ page }) => {
  await setup(page)
  await page.route('**' + api + actions.checkInStatus, (route) =>
    route.fulfill({
      status: 409,
      json: { detail: 'A submitted thank-you locks gift receipt at Yes.' },
    }),
  )
  await page.goto(root + pages.actions)
  await page.getByLabel('Participant for check-in status').selectOption('id0')
  await page.getByLabel('Check-in purpose').selectOption('receipt')
  await page.getByLabel('New check-in status').selectOption('no')
  await page.getByRole('button', { name: 'Save check-in status' }).click()
  await expect(page.getByRole('alert')).toContainText('submitted thank-you')
  expect(page.url()).toContain(pages.actions)
})

test('receipt campaigns show the dispatch gate and submit the force override', async ({ page }) => {
  await setup(page)
  await page.goto(root + pages.email)
  await page.getByLabel('Campaign').selectOption('receipt_request')
  await expect(page.getByText('0 of 1 (30%) marked Dispatched')).toBeVisible()
  await page.getByRole('checkbox', { name: 'Send early anyway' }).check()
  await page.getByLabel('Delivery').selectOption('webhook')
  const request = page.waitForRequest('**' + api + actions.email)
  await page.getByRole('button', { name: 'Send campaign' }).click()
  expect((await request).postData()).toContain('name="force_early"')
})

for (const status of [409, 502]) {
  test(`campaign ${status} failure stays on Email and duplicate clicks send once`, async ({
    page,
  }) => {
    await setup(page)
    let attempts = 0
    await page.route('**' + api + actions.email, (route) => {
      attempts++
      expect(route.request().postData()).toContain('retry_at')
      return route.fulfill({
        status,
        json: { detail: 'Check delivery before retrying.' },
      })
    })
    await page.goto(root + pages.email)
    await page.getByRole('button', { name: /retry failed/i }).evaluate((button) => {
      button.click()
      button.click()
    })
    await expect(page.getByRole('alert')).toContainText('Check delivery')
    expect(page.url()).toContain(pages.email)
    expect(attempts).toBe(1)
    await page.reload()
    expect(attempts).toBe(1)
  })
}

test('active worker queue and stale warning use server-provided state', async ({ page }) => {
  await page.route(
    (url) => url.pathname.startsWith(api),
    (route) =>
      route.fulfill({
        json: {
          ...overview,
          email_provider: 'local_worker',
          delivery_mode: 'queue',
          provider_label: 'Queue for active worker (SMTP)',
          provider_ready: true,
          worker_stale: true,
          queue_enabled: true,
          deliveries: {
            invites: {
              sent: [],
              failed: [],
              recorded_at: 'latest',
              queued_count: 2,
              sending_count: 1,
              skipped_count: 1,
            },
          },
        },
      }),
  )
  await page.goto(root + pages.email)
  await page.getByLabel('Delivery').selectOption('queue')
  await expect(page.getByRole('button', { name: 'Queue campaign' })).toBeVisible()
  await expect(page.getByText(/Sending · 1 sending · 2 pending/)).toBeVisible()
  await expect(page.getByRole('alert')).toContainText('waiting for an active consumer')
  await page.goto(root)
  await expect(page.getByRole('alert')).toContainText(
    'Queued mail is waiting for an active consumer',
  )
  await expect(page.getByText('Email requests · Queue for active worker (SMTP)')).toBeVisible()
  await page.getByRole('button', { name: 'Open email' }).click()
  await expect(page.getByText('Email requests · Queue for active worker (SMTP)')).toBeVisible()
  expect(page.url()).toContain(pages.email)
})

test('download expiry clears the view and login never repeats it', async ({ page }) => {
  const calls = await setup(page)
  let downloads = 0
  await page.route('**' + root + exportsByKind.template, (route) => {
    downloads++
    return route.fulfill({ status: 401, json: { detail: 'Unauthorized' } })
  })
  await page.goto(root + pages.setup)
  await page.getByRole('button', { name: /sample workbook/i }).click()
  await page.getByLabel('Organizer PIN').fill('test')
  await page.getByRole('button', { name: 'Show PIN' }).click()
  await expect(page.getByLabel('Organizer PIN')).toHaveAttribute('type', 'text')
  await page.getByLabel('Authenticator code').fill('123456')
  await page.getByRole('button', { name: 'Sign in' }).click()
  await expect(page.getByText('Draw integrity')).toBeVisible()
  expect(downloads).toBe(1)
  await page.getByRole('button', { name: 'Sign out' }).click()
  await expect(page.getByLabel('Organizer PIN')).toBeVisible()
  expect(calls).toEqual([pages.overview, actions.logout])
})
test('loading keeps its space until a lazily loaded tab appears', async ({ page }) => {
  await setup(page)
  await page.addInitScript(() => {
    window.contentHeights = []
    const sample = () => {
      const content = document.querySelector('.organizer-shell > div:last-child')
      if (content) window.contentHeights.push(content.getBoundingClientRect().height)
      requestAnimationFrame(sample)
    }
    requestAnimationFrame(sample)
  })
  await page.goto(root + pages.board)
  await expect(page.getByRole('button', { name: 'Reveal Match 0' })).toBeVisible()
  const heights = await page.evaluate(() => window.contentHeights)
  const loading = heights[0]
  expect(Math.min(...heights)).toBeGreaterThanOrEqual(loading)
})
test('locked Reveal Day tab shows the server countdown without export controls', async ({
  page,
}) => {
  await setup(page, {
    board: {
      locked: true,
      reveal_at_utc: '2026-12-21T00:00:02Z',
      reveal_at_label: 'Dec 21st at 00:00 UTC',
      server_now_utc: '2026-12-21T00:00:00Z',
      draw_ready: true,
      participant_count: 3,
      pairs: [],
    },
  })
  await page.goto(root + pages.board)
  await expect(page.getByRole('timer')).toBeVisible()
  await expect(page.getByText(/Dec 21st at 00:00 UTC/)).toBeVisible()
  await expect(page.getByRole('button', { name: 'Export pairings' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Reveal all' })).toHaveCount(0)
})

test('board reveals individually, editor previews, cancels and confirms once', async ({ page }) => {
  const calls = await setup(page)
  await page.goto(root + pages.board)
  await expect(page.getByText('Member 0')).not.toBeVisible()
  await page.getByRole('button', { name: 'Reveal Match 0' }).click()
  await expect(page.getByText('Member 0')).toBeVisible()
  await page.goto(root + pages.editor)
  await page.getByLabel('Eligible giver').fill('Member 0')
  await page.getByRole('button', { name: 'Generate preview' }).click()
  await expect(page.getByText('New match')).toHaveCount(3)
  await page.getByRole('button', { name: 'Cancel' }).click()
  expect(calls).toHaveLength(1)
  await page.getByLabel('Eligible giver').fill('Member 0')
  await page.getByLabel('Shortlist').check()
  await page.getByRole('checkbox', { name: /Member 1/ }).check()
  await page.getByRole('button', { name: 'Generate preview' }).click()
  await page.getByRole('button', { name: 'Reroll again' }).click()
  await page.getByRole('button', { name: 'Confirm swap' }).click()
  await expect(page.getByText('Draw integrity')).toBeVisible()
  expect(calls).toHaveLength(4)
})
test('server deadlines expire without polling and pairing tools stay visible', async ({ page }) => {
  await page.clock.install()
  let reads = 0
  await page.route(
    (url) => url.pathname === api,
    (route) => {
      if (route.request().method() === 'POST')
        return route.fulfill({ status: 401, json: { detail: 'Invalid credentials' } })
      reads++
      return route.fulfill({
        headers: { 'X-Session-Seconds': '60' },
        json: overview,
      })
    },
  )
  await page.goto(root)
  await expect(page.getByRole('button', { name: 'Pairing editor' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Reveal day' })).toBeVisible()
  await expect(page.getByText(/Email queue ·/)).toHaveCount(0)
  await page.clock.fastForward(61000)
  await expect(page.getByText('Draw integrity')).toHaveCount(0)
  await page.getByLabel('Organizer PIN').fill('test')
  await page.getByLabel('Authenticator code').fill('123456')
  await page.getByRole('button', { name: 'Sign in' }).click()
  await expect(page.getByRole('alert')).toHaveText('Invalid credentials')
  expect(reads).toBe(1)
})
test('workbook and draft downloads preserve names; manual and reset forms stay separate', async ({
  page,
}) => {
  await setup(page)
  for (const [path, filename, label] of [
    [root + exportsByKind.template, 'sample_participants.xlsx', 'Sample workbook'],
    [api + actions.email, 'drafts.zip', 'Download drafts'],
  ]) {
    await page.route('**' + path, (route) =>
      route.fulfill({
        headers: { 'Content-Disposition': `attachment; filename="${filename}"` },
        body: 'fixture',
      }),
    )
    await page.goto(root + (filename.endsWith('zip') ? pages.email : pages.setup))
    const download = page.waitForEvent('download')
    await page.getByRole('button', { name: label }).click()
    expect((await download).suggestedFilename()).toBe(filename)
  }
  await page.goto(root + pages.actions)
  await page.getByRole('combobox', { name: 'Participant', exact: true }).selectOption('id1')
  await page.getByRole('checkbox', { name: /outside the app/ }).check()
  const manual = page.waitForRequest('**' + api + actions.manual)
  await page.getByRole('button', { name: 'Record manual send' }).click()
  expect((await manual).postData()).toContain('confirmed')
  await expect(page.getByRole('heading', { name: 'Manual direct reveal' })).toBeVisible()
  expect(page.url()).toContain(pages.actions)
  await page.goto(root + pages.actions)
  await page.getByLabel('Reset scope').selectOption('all')
  const reset = page.waitForRequest('**' + api + actions.reset)
  await page.getByRole('button', { name: 'Reset status' }).click()
  expect((await reset).postData()).not.toContain('giver_id')
})
test('stale pairing confirmation requires another preview', async ({ page }) => {
  await setup(page)
  await page.goto(root + pages.editor)
  await page.getByLabel('Eligible giver').fill('id0')
  await page.getByRole('button', { name: 'Generate preview' }).click()
  await expect(page.getByRole('button', { name: 'Confirm swap' })).toBeVisible()
  await page.route('**' + api + pages.editor, (route) =>
    route.fulfill({ status: 409, json: { detail: 'Draw changed. Preview again.' } }),
  )
  await page.getByRole('button', { name: 'Confirm swap' }).click()
  await expect(page.getByRole('alert')).toHaveText(/Preview again/)
  await expect(page.getByRole('button', { name: 'Confirm swap' })).toHaveCount(0)
})
test('Email supports direct loads and browser history navigation', async ({ page }) => {
  await setup(page)
  await page.goto(root + pages.email)
  await expect(page.getByRole('heading', { name: 'Campaigns' })).toBeVisible()
  await page.getByRole('button', { name: 'Activity', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Participant activity' })).toBeVisible()
  await page.goBack()
  await expect(page.getByRole('heading', { name: 'Campaigns' })).toBeVisible()
  await page.goForward()
  await expect(page.getByRole('heading', { name: 'Participant activity' })).toBeVisible()
})

test('switching tabs is instant without remounting, loading flashes or width shifts', async ({
  page,
}) => {
  let overviewReads = 0
  await setup(page)
  await page.route(
    (url) =>
      [pages.overview, pages.setup, pages.email, pages.actions].some(
        (suffix) => url.pathname === api + suffix,
      ),
    (route) => {
      if (route.request().method() === 'GET') overviewReads++
      return route.fallback()
    },
  )
  await page.goto(root)
  await expect(page.getByRole('heading', { name: 'Draw overview' })).toBeVisible()
  expect(
    await page.evaluate(() => getComputedStyle(document.documentElement).scrollbarGutter),
  ).toBe('stable')
  const panel = page.locator('.organizer-shell')
  const before = await panel.boundingBox()
  await page.locator('main').evaluate((node) => {
    node.dataset.mountedShell = '1'
  })
  await page.getByRole('button', { name: 'Setup' }).click()
  await expect(page.getByRole('heading', { name: 'Participant setup' })).toBeVisible()
  await expect(page.getByText('Loading...', { exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: 'Email' }).click()
  await expect(page.getByRole('heading', { name: 'Campaigns' })).toBeVisible()
  await expect(page.getByText('Loading...', { exact: true })).toHaveCount(0)
  await page.getByRole('button', { name: 'Reveal tools' }).click()
  await expect(page.getByRole('heading', { name: 'Manual direct reveal' })).toBeVisible()
  await expect(page.getByText('Loading...', { exact: true })).toHaveCount(0)
  expect(await page.locator('main').evaluate((node) => node.dataset.mountedShell)).toBe('1')
  expect(overviewReads).toBe(1)
  const after = await panel.boundingBox()
  expect(after.x).toBe(before.x)
  expect(after.width).toBe(before.width)
})
test('formats UTC timestamps and shows active draw roster on Setup when form signups are empty', async ({
  page,
}) => {
  await page.route(
    (url) => url.pathname.startsWith(api),
    (route) =>
      route.fulfill({
        json: {
          ...overview,
          registrations: [],
          registration_open: false,
          proof: {
            participant_count: 3,
            cycle_length: 3,
            verified_at: '2026-12-11T11:48:01.700891+00:00',
          },
          entries: entries.map((entry, index) => ({
            ...entry,
            last_revealed_at: index === 0 ? '2026-12-16T22:24:45.123456+00:00' : null,
          })),
        },
      }),
  )
  await page.goto(root)
  await page.getByRole('button', { name: 'Activity', exact: true }).click()
  await expect(page.getByText('Wed, 16 Dec 2026 at 22:24 UTC')).toBeVisible()
  const headerAligns = await page
    .locator('table th')
    .evaluateAll((cells) => cells.map((cell) => getComputedStyle(cell).textAlign))
  expect(headerAligns).toEqual([
    'center',
    'center',
    'center',
    'center',
    'center',
    'center',
    'center',
  ])
  await page.getByText('Verification details').click()
  await expect(page.getByText('11 December 2026 at 11:48:01.700 UTC')).toBeVisible()
  await expect(page.locator('.organizer-shell')).not.toContainText('+00:00')
  await page.getByRole('button', { name: 'Setup' }).click()
  await expect(page.getByRole('heading', { name: '3 in active draw' })).toBeVisible()
  await expect(page.getByText('Loaded from active draw · 0 new form signups')).toBeVisible()
  await expect(page.getByText('Member 0')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Initialize from registrations' })).toBeDisabled()
})
test('back navigation restores the scroll position and new pages start at the top', async ({
  page,
}) => {
  await setup(page)
  await page.setViewportSize({ width: 375, height: 420 })
  await page.goto(root)
  await expect(page.getByText('Draw integrity')).toBeVisible()
  // Late font swaps change heights, so measure only once fonts have loaded.
  await page.evaluate(() => document.fonts.ready)
  await page.evaluate(() => window.scrollTo(0, 150))
  const before = await page.evaluate(() => window.scrollY)
  expect(before).toBeGreaterThan(0)
  // A dispatched click avoids Playwright scrolling the tab into view first.
  await page.getByRole('button', { name: 'Setup', exact: true }).dispatchEvent('click')
  await expect(page.getByRole('heading', { name: 'Participant setup' })).toBeVisible()
  expect(await page.evaluate(() => window.scrollY)).toBe(0)
  await page.goBack()
  await expect(page.getByText('Draw integrity')).toBeVisible()
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(before)
})
