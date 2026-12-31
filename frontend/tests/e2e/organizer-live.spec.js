import { expect, test } from '@playwright/test'

const ROOT = '/test-organizer'
const ADMIN_API = `${ROOT}/api`
const INITIAL_REVISIONS = {
  overview: 'overview-1',
  activity: 'activity-1',
  setup: 'setup-1',
  email: 'email-1',
  actions: 'actions-1',
  pairings: 'pairings-1',
  'pairing-editor': 'editor-1',
}

function makeOverview() {
  return {
    event: { event_title: 'Secret Santa' },
    exchange_stages: [
      { stage: 'registration', label: 'Registration', state: 'completed' },
      { stage: 'matching', label: 'Match & Unwrap', state: 'current' },
      { stage: 'dispatch', label: 'Send Gift', state: 'upcoming' },
      { stage: 'delivery', label: 'Receive Gift', state: 'upcoming' },
      { stage: 'reveal_day', label: 'Reveal Day', state: 'upcoming' },
    ],
    draw_id: 'draw-live',
    manifest_hash: 'a'.repeat(64),
    integrity_ok: true,
    proof: null,
    arrival_label: 'December 25',
    message: null,
    entries: [
      {
        giver_id: 'p_001',
        giver_name: 'Member One',
        giver_email: 'member1@example.com',
        status: 'PENDING',
        dispatched: null,
        received: null,
        reveal_count: 0,
        first_revealed_at: null,
        last_revealed_at: null,
        dispatched_at: null,
        received_at: null,
      },
      {
        giver_id: 'p_002',
        giver_name: 'Member Two',
        giver_email: 'member2@example.com',
        status: 'PENDING',
        dispatched: null,
        received: null,
        reveal_count: 0,
        first_revealed_at: null,
        last_revealed_at: null,
        dispatched_at: null,
        received_at: null,
      },
    ],
    registrations: [],
    registration_open: true,
    counts: {
      total_count: 2,
      revealed_count: 0,
      pending_count: 2,
      fallback_count: 0,
      dispatched_yes_count: 0,
      dispatched_no_count: 0,
      not_dispatched_count: 2,
      received_yes_count: 0,
      received_no_count: 0,
      not_received_count: 2,
    },
    submissions: {
      '/toggle-registration': 'toggle',
      '/check-in-status': 'check-in-status',
    },
    deliveries: {},
    queue_enabled: false,
    queue: null,
    email_provider: 'local_worker',
    delivery_mode: 'queue',
    provider_label: 'Local worker',
    provider_ready: true,
    provider_note: null,
    worker_checked_at: null,
    worker_stale: false,
    receipt_min_dispatched_percent: 50,
    receipt_required_dispatched: 1,
    relay: false,
  }
}

async function installLiveSource(context) {
  await context.addInitScript(() => {
    class BrowserEventSource {
      listeners = new Map()
      closed = false

      constructor(url) {
        this.url = url
        window.__organizerSse = this
      }

      addEventListener(name, listener) {
        const listeners = this.listeners.get(name) ?? []
        listeners.push(listener)
        this.listeners.set(name, listeners)
      }

      removeEventListener(name, listener) {
        const listeners = this.listeners.get(name) ?? []
        this.listeners.set(
          name,
          listeners.filter((candidate) => candidate !== listener),
        )
      }

      close() {
        this.closed = true
      }

      emit(name, payload) {
        for (const listener of this.listeners.get(name) ?? []) {
          listener({ data: JSON.stringify(payload) })
        }
      }
    }

    window.EventSource = BrowserEventSource
  })
}

test('participant reveal updates the organizer live without reload or overflow', async ({
  page,
  context,
}) => {
  test.slow()
  await installLiveSource(context)
  let overview = makeOverview()
  const adminReads = []

  await context.route('**/api**', async (route) => {
    const request = route.request()
    const url = new URL(request.url())
    if (url.pathname === '/api/reveal') {
      const body = new URLSearchParams(request.postData() ?? '')
      expect(body.get('giver_id')).toBe('p_001')
      expect(body.get('pin')).toBe('test-only')
      overview = structuredClone(overview)
      overview.entries[0] = {
        ...overview.entries[0],
        status: 'REVEALED',
        reveal_count: 1,
        first_revealed_at: '2026-12-20T10:00:10+00:00',
        last_revealed_at: '2026-12-20T10:00:10+00:00',
      }
      overview.counts.revealed_count = 1
      overview.counts.pending_count = 1
      await page.evaluate(() => {
        window.__organizerSse.emit('update', {
          revisions: {
            overview: 'overview-2',
            activity: 'activity-2',
            actions: 'actions-2',
            'pairing-editor': 'editor-2',
          },
          server_time: '2026-12-20T10:00:10+00:00',
          session_seconds: 890,
        })
      })
      return route.fulfill({
        json: {
          draw_id: overview.draw_id,
          recipient: { name: 'Match One' },
          commitment_prefix: 'commitment',
          reveal_count: 1,
          dispatch_visible: false,
          receipt_visible: false,
          dispatch_request: false,
          receipt_request: false,
        },
      })
    }
    if (url.pathname === `${ADMIN_API}/check-in-status`) {
      const body = request.postDataBuffer()?.toString() ?? ''
      expect(body).toContain('name="giver_id"\r\n\r\np_002')
      expect(body).toContain('name="purpose"\r\n\r\nreceipt')
      expect(body).toContain('name="status_value"\r\n\r\nyes')
      overview = structuredClone(overview)
      overview.entries[1] = {
        ...overview.entries[1],
        received: true,
        received_at: '2026-12-20T10:00:20+00:00',
      }
      overview.counts.received_yes_count = 1
      overview.counts.not_received_count = 1
      await page.evaluate(() => {
        window.__organizerSse.emit('update', {
          revisions: {
            overview: 'overview-3',
            activity: 'activity-3',
            actions: 'actions-3',
            'pairing-editor': 'editor-3',
          },
          server_time: '2026-12-20T10:00:20+00:00',
          session_seconds: 880,
        })
      })
      return route.fulfill({ json: { destination: `${ROOT}/actions` } })
    }
    if (url.pathname.startsWith(ADMIN_API)) {
      adminReads.push({
        path: url.pathname.slice(ADMIN_API.length),
        background: request.headers()['x-organizer-sync'],
      })
      return route.fulfill({ json: structuredClone(overview) })
    }
    if (url.pathname === '/api/' || url.pathname === '/api') {
      return route.fulfill({
        json: {
          event: { event_title: 'Secret Santa' },
          draw_ready: true,
          registration_open: false,
          registered_count: 2,
          participants: [
            { giver_id: 'p_001', name: 'Member One' },
            { giver_id: 'p_002', name: 'Member Two' },
          ],
        },
      })
    }
    return route.continue()
  })

  await page.goto(ROOT)
  await expect(page.getByRole('heading', { name: 'Draw overview' })).toBeVisible()
  await page.evaluate((revisions) => {
    window.__organizerSse.emit('snapshot', {
      revisions,
      server_time: '2026-12-20T10:00:00+00:00',
      session_seconds: 900,
    })
  }, INITIAL_REVISIONS)

  const participant = await context.newPage()
  await participant.goto('/')
  await participant.getByLabel('Your name').selectOption('p_001')
  await participant.getByLabel('Private PIN').fill('test-only')
  await participant.getByRole('button', { name: 'Reveal my match' }).click()
  await participant.getByRole('button', { name: 'Unwrap your gift' }).click()
  await expect(participant.getByText('Match One')).toBeVisible()

  await expect(page.getByText('1 / 2')).toBeVisible()
  await expect(page.getByText('1 pending')).toBeVisible()
  await expect(page.getByRole('button', { name: 'Activity, update available' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Reveal tools, update available' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Email', exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Setup' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Reveal day' })).toBeVisible()

  const organizer = await context.newPage()
  await organizer.goto(`${ROOT}/actions`)
  await organizer.getByLabel('Participant for check-in status').selectOption('p_002')
  await organizer.getByLabel('Check-in purpose').selectOption('receipt')
  await organizer.getByLabel('New check-in status').selectOption('yes')
  await organizer.getByRole('button', { name: 'Save check-in status' }).click()
  await expect(page.getByRole('button', { name: 'Activity, update available' })).toBeVisible()
  await organizer.close()
  await expect
    .poll(() => adminReads.some((read) => read.path === '' && read.background === 'background'))
    .toBe(true)

  await page.getByRole('button', { name: 'Activity, update available' }).click()
  await expect(page.getByRole('heading', { name: 'Participant activity' })).toBeVisible()
  await expect(page.getByText('REVEALED', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Edit received status for p_002' })).toHaveText(
    'Yes',
  )
  await expect(page.getByRole('button', { name: 'Activity' })).toBeVisible()
  await expect
    .poll(() =>
      adminReads.some((read) => read.path === '/activity' && read.background !== 'background'),
    )
    .toBe(true)

  await page.evaluate(() => {
    window.__organizerSse.emit('update', {
      revisions: { email: 'email-2' },
      server_time: '2026-12-20T10:00:20+00:00',
      session_seconds: 880,
    })
  })
  await page.getByRole('button', { name: 'Email, update available' }).click()
  await expect(page.getByRole('heading', { name: 'Campaigns' })).toBeVisible()
  await expect
    .poll(() =>
      adminReads.some((read) => read.path === '/email' && read.background !== 'background'),
    )
    .toBe(true)

  await page.evaluate(() => {
    window.__organizerSse.emit('update', {
      revisions: { email: 'email-3' },
      server_time: '2026-12-20T10:00:30+00:00',
      session_seconds: 870,
    })
  })
  await expect
    .poll(() =>
      adminReads.some((read) => read.path === '/email' && read.background === 'background'),
    )
    .toBe(true)
  await expect(page.getByRole('button', { name: 'Email', exact: true })).toBeVisible()

  const readsBeforeRefresh = adminReads.length
  await page.getByRole('button', { name: 'Refresh organizer data' }).click()
  await expect.poll(() => adminReads.length).toBe(readsBeforeRefresh + 1)
  await expect(page.getByText(/Live · Updated/)).toBeVisible()

  const layout = await page.evaluate(() => {
    const utility = document.querySelector('.organizer-utility-bar')
    const nav = document.querySelector('.organizer-nav')
    const toolbar = document.querySelector('.organizer-toolbar')

    const rectsWithin = (root) =>
      root
        ? [...root.querySelectorAll('button')]
            .map((button) => button.getBoundingClientRect())
            .filter((rect) => rect.width > 0 && rect.height > 0)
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
      utilityOverlap: hasOverlap(rectsWithin(utility)),
      navOverlap: hasOverlap(rectsWithin(nav)),
      toolbarOverlap: hasOverlap(rectsWithin(toolbar)),
    }
  })
  expect(layout).toEqual({
    overflow: false,
    utilityOverlap: false,
    navOverlap: false,
    toolbarOverlap: false,
  })
})
