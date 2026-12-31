// @vitest-environment jsdom
import { useState } from 'react'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'
import { ApiProvider } from '../../src/app/providers'
import { pages, actions } from '../../src/features/organizer/routes'
import { createOrganizerLiveStore, tabFor } from '../../src/features/organizer/live-store'
import { ApiError } from '../../src/shared/api/client'
import { LiveStatusBar } from '../../src/features/organizer/live-status'
import { Organizer, OrganizerTabButton } from '../../src/features/organizer/organizer'

const ROOT = '/test-organizer'
const INITIAL_REVISIONS = {
  overview: 'overview-1',
  activity: 'activity-1',
  setup: 'setup-1',
  email: 'email-1',
  actions: 'actions-1',
  pairings: 'pairings-1',
  'pairing-editor': 'editor-1',
}

class FakeEventSource {
  static instances = []

  listeners = new Map()
  close = vi.fn()

  constructor(url) {
    this.url = url
    FakeEventSource.instances.push(this)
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

  emitRaw(name, data) {
    for (const listener of this.listeners.get(name) ?? []) listener({ data })
  }

  emit(name, payload) {
    this.emitRaw(name, JSON.stringify(payload))
  }
}

function makeOverview() {
  return {
    event: { event_title: 'Secret Santa' },
    draw_id: 'draw-1',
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
    submissions: {},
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
    exchange_stages: [
      { stage: 'registration', label: 'Registration', state: 'completed' },
      { stage: 'matching', label: 'Match & Unwrap', state: 'completed' },
      { stage: 'dispatch', label: 'Send Gift', state: 'current' },
      { stage: 'delivery', label: 'Receive Gift', state: 'upcoming' },
      { stage: 'reveal_day', label: 'Reveal Day', state: 'upcoming' },
    ],
  }
}

function makeSettings(eventName = 'Secret Santa') {
  const settings = {
    event_name: eventName,
    event_budget: '500',
    event_currency: 'INR',
    dispatch_date: null,
    arrival_date: null,
    reveal_date: null,
    automation_enabled: false,
    event_timezone: 'UTC',
    draw_at: null,
    reveal_reminder_at: null,
    direct_reveal_at: null,
    dispatch_request_at: null,
    dispatch_reminder_at: null,
    receipt_request_at: null,
    receipt_reminder_at: null,
    reveal_day_at: null,
    thank_you_at: null,
    email_worker_poll_seconds: 60,
    dispatch_email_max_age_seconds: 604800,
    receipt_email_max_age_seconds: 604800,
    receipt_min_dispatched_percent: 30,
    pin_recovery_minutes: 60,
    recovery_email_cooldown_seconds: 300,
    recovery_ip_max_requests: 10,
  }
  return {
    event: { event_title: eventName },
    message: null,
    environment: 'test',
    expected_updated_at: null,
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
    settings: Object.fromEntries(
      Object.entries(settings).map(([name, value]) => [
        name,
        { value, default: value, is_default: true },
      ]),
    ),
    submissions: { '/settings': 'settings-token' },
  }
}

function makeEditor() {
  return {
    event: { event_title: 'Secret Santa' },
    message: null,
    rows: [
      { giver_id: 'p_001', giver: 'Member One', recipient: 'Match One', eligible: true },
      { giver_id: 'p_002', giver: 'Member Two', recipient: 'Match Two', eligible: true },
      { giver_id: 'p_003', giver: 'Member Three', recipient: 'Match Three', eligible: true },
    ],
    changes: [],
    confirmation: null,
    only_option: false,
  }
}

function changed(value) {
  return structuredClone(value)
}

function deferred() {
  let resolve
  let reject
  const promise = new Promise((complete, fail) => {
    resolve = complete
    reject = fail
  })
  return { promise, resolve, reject }
}

function OrganizerHarness({ api, signIn = vi.fn(), initialPath = pages.overview }) {
  const [path, setPath] = useState(initialPath)
  return (
    <ApiProvider.Provider value={api}>
      <Organizer
        root={ROOT}
        path={path}
        revision={1}
        login={false}
        navigate={(nextPath) => setPath(nextPath.slice(ROOT.length))}
        signIn={signIn}
      />
    </ApiProvider.Provider>
  )
}

beforeEach(() => {
  FakeEventSource.instances = []
  vi.stubGlobal('EventSource', FakeEventSource)
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

function createStore({ signIn = vi.fn(), activeTab = 'overview' } = {}) {
  return createOrganizerLiveStore({
    url: `${ROOT}/api/events`,
    activeTab,
    signIn,
    reconnectDelayMs: 10,
  })
}

describe('external organizer live store', () => {
  test('Email has its own organizer route and live tab key', () => {
    expect(pages.email).toBe('/email')
    expect(tabFor(pages.email)).toBe('email')
  })

  test('heartbeat updates only the isolated status subscriber', async () => {
    const store = createStore()
    let shellRenders = 0

    function StatusShell() {
      shellRenders++
      return <LiveStatusBar store={store} onRefresh={vi.fn()} />
    }

    store.start()
    const view = render(<StatusShell />)
    const source = FakeEventSource.instances[0]
    source.emit('snapshot', {
      revisions: INITIAL_REVISIONS,
      server_time: '2026-12-20T10:00:00+00:00',
      session_seconds: 900,
    })
    await waitFor(() => expect(screen.getByText(/Live/)).toBeTruthy())
    const afterSnapshot = shellRenders
    source.emit('heartbeat', {
      server_time: '2026-12-20T10:00:25+00:00',
      session_seconds: 875,
    })

    await waitFor(() => expect(store.getStatus().serverTime).toBe('2026-12-20T10:00:25+00:00'))
    expect(shellRenders).toBe(afterSnapshot)
    expect(screen.getByText(/Live/)).toBeTruthy()
    expect(store.getStatus().serverTime).toBe('2026-12-20T10:00:25+00:00')
    view.unmount()
    store.stop()
  })

  test('a closed live store renders as disconnected', async () => {
    const store = createStore()
    store.start()
    const source = FakeEventSource.instances[0]
    render(<LiveStatusBar store={store} onRefresh={vi.fn()} />)

    source.emit('session-expired', { server_time: '2026-12-20T10:15:00+00:00' })
    store.stop()

    await waitFor(() => expect(screen.getByText('Disconnected')).toBeTruthy())
    expect(store.getStatus().connection).toBe('closed')
  })

  test('snapshot is a baseline and later inactive updates expose a clearable dot', async () => {
    const store = createStore()
    store.start()
    const source = FakeEventSource.instances[0]
    source.emit('snapshot', {
      revisions: INITIAL_REVISIONS,
      server_time: '2026-12-20T10:00:00+00:00',
      session_seconds: 900,
    })
    const onActivate = vi.fn(() => store.activateTab('activity'))

    render(
      <OrganizerTabButton
        store={store}
        tab="activity"
        label="Activity"
        active={false}
        onActivate={onActivate}
      />,
    )
    expect(screen.getByRole('button', { name: 'Activity' })).toBeTruthy()

    source.emit('update', {
      revisions: { activity: 'activity-2' },
      server_time: '2026-12-20T10:00:10+00:00',
      session_seconds: 890,
    })
    const unread = await screen.findByRole('button', { name: 'Activity, update available' })
    expect(unread).toBeTruthy()
    fireEvent.click(unread)
    expect(onActivate).toHaveBeenCalledOnce()
    expect(store.isUnread('activity')).toBe(false)
    store.stop()
  })

  test('malformed SSE frames do not mutate live state and a later valid frame recovers', () => {
    const store = createStore()
    store.start()
    const source = FakeEventSource.instances[0]

    expect(() => source.emitRaw('snapshot', '{broken-json')).toThrow(SyntaxError)
    expect(store.getStatus().connection).toBe('connecting')
    expect(source.close).not.toHaveBeenCalled()

    source.emit('snapshot', {
      revisions: INITIAL_REVISIONS,
      server_time: '2026-12-20T10:00:00+00:00',
      session_seconds: 900,
    })
    expect(store.getStatus().connection).toBe('live')
    expect(store.getStatus().serverTime).toBe('2026-12-20T10:00:00+00:00')
    store.stop()
  })

  test('reconnect detaches the old source and preserves revision epochs across the same baseline', () => {
    vi.useFakeTimers()
    const store = createStore()
    store.start()
    const oldSource = FakeEventSource.instances[0]
    oldSource.emit('snapshot', {
      revisions: INITIAL_REVISIONS,
      server_time: '2026-12-20T10:00:00+00:00',
      session_seconds: 900,
    })
    oldSource.emit('update', {
      revisions: { overview: 'overview-2' },
      server_time: '2026-12-20T10:00:01+00:00',
      session_seconds: 899,
    })
    expect(store.getRevisionEpoch('overview')).toBe(1)

    oldSource.emit('error', {})
    expect(oldSource.close).toHaveBeenCalledOnce()
    expect(store.getStatus().connection).toBe('reconnecting')
    vi.advanceTimersByTime(10)
    const newSource = FakeEventSource.instances[1]
    newSource.emit('snapshot', {
      revisions: { ...INITIAL_REVISIONS, overview: 'overview-2' },
      server_time: '2026-12-20T10:00:02+00:00',
      session_seconds: 898,
    })
    expect(store.getRevisionEpoch('overview')).toBe(1)

    newSource.emit('update', {
      revisions: { overview: 'overview-3' },
      server_time: '2026-12-20T10:00:03+00:00',
      session_seconds: 897,
    })
    expect(store.getRevisionEpoch('overview')).toBe(2)
    oldSource.emit('update', {
      revisions: { overview: 'overview-4' },
      server_time: '2026-12-20T10:00:04+00:00',
      session_seconds: 896,
    })
    expect(store.getRevisionEpoch('overview')).toBe(2)
    store.stop()
  })
})

describe('organizer live synchronization', () => {
  test('header owns live controls while the toolbar contains only the organizer navigation', async () => {
    const api = {
      read: vi.fn(async () => changed(makeOverview())),
      prime: vi.fn(),
      submit: vi.fn(),
      download: vi.fn(),
    }
    const { container } = render(<OrganizerHarness api={api} />)
    await screen.findByRole('heading', { name: 'Draw overview' })

    const header = container.querySelector('.organizer-header')
    const refresh = screen.getByRole('button', { name: 'Refresh organizer data' })
    const signOut = screen.getByRole('button', { name: 'Sign out' })
    expect(header).toBeTruthy()
    expect(header.contains(refresh)).toBe(true)
    expect(header.contains(signOut)).toBe(true)
    expect(header.querySelector('[role="status"]')).toBeTruthy()

    const toolbar = container.querySelector('.organizer-toolbar')
    expect(Array.from(toolbar.children)).toHaveLength(1)
    const nav = toolbar.firstElementChild
    expect(nav.getAttribute('aria-label')).toBe('Organizer')
    expect(Array.from(nav.querySelectorAll('button'), (button) => button.textContent)).toEqual([
      'Overview',
      'Activity',
      'Setup',
      'Email',
      'Reveal tools',
      'Settings',
      'Reveal day',
      'Pairing editor',
    ])
  })

  test('exchange stages render in the header independently of automation', async () => {
    const data = makeOverview()
    data.automation_enabled = false
    const api = {
      read: vi.fn(async () => changed(data)),
      prime: vi.fn(),
      submit: vi.fn(),
      download: vi.fn(),
    }
    const { container } = render(<OrganizerHarness api={api} />)
    await screen.findByRole('heading', { name: 'Draw overview' })

    const header = container.querySelector('.organizer-header')
    const rail = header.querySelector('[aria-label="Exchange stages"]')
    const items = Array.from(rail.querySelectorAll('.exchange-stage-item'))
    expect(Array.from(items, (item) => item.textContent)).toEqual([
      'Registration',
      'Match & Unwrap',
      'Send Gift',
      'Receive Gift',
      'Reveal Day',
    ])
    expect(Array.from(items, (item) => item.dataset.state)).toEqual([
      'completed',
      'completed',
      'current',
      'upcoming',
      'upcoming',
    ])
    expect(items.filter((item) => item.getAttribute('aria-current') === 'step')).toHaveLength(1)
    expect(items[2].getAttribute('aria-current')).toBe('step')
    expect(
      Array.from(items, (item) =>
        Array.from(item.querySelectorAll('[data-connector]'), (connector) =>
          connector.getAttribute('data-connector'),
        ),
      ),
    ).toEqual([
      ['solid', 'solid'],
      ['solid', 'solid'],
      ['solid', 'dashed'],
      ['dashed', 'dashed'],
      ['dashed', 'dashed'],
    ])
    expect(rail.querySelectorAll('.exchange-stage-dot-current')).toHaveLength(1)
    expect(screen.queryByText('Completed')).toBeNull()
    expect(screen.queryByText('Active')).toBeNull()
    expect(screen.queryByText('Upcoming')).toBeNull()
  })

  test('ExchangeStageRail completes the final rail when Reveal Day is current', async () => {
    const data = makeOverview()
    data.exchange_stages = data.exchange_stages.map((step) =>
      step.stage === 'reveal_day' ? { ...step, state: 'current' } : { ...step, state: 'completed' },
    )
    const api = {
      read: vi.fn(async () => changed(data)),
      prime: vi.fn(),
      submit: vi.fn(),
      download: vi.fn(),
    }
    const { container } = render(<OrganizerHarness api={api} />)
    await screen.findByRole('heading', { name: 'Draw overview' })

    const rail = container.querySelector('[aria-label="Exchange stages"]')
    const lastItem = rail.querySelector('[data-stage="reveal_day"]')
    expect(
      Array.from(lastItem.querySelectorAll('[data-connector]'), (connector) =>
        connector.getAttribute('data-connector'),
      ),
    ).toEqual(['solid', 'solid'])
  })

  test('direct Email loads render the dedicated workspace', async () => {
    const api = {
      read: vi.fn(async () => changed(makeOverview())),
      prime: vi.fn(),
      submit: vi.fn(),
      download: vi.fn(),
    }
    render(<OrganizerHarness api={api} initialPath={pages.email} />)

    await screen.findByRole('heading', { name: 'Campaigns' })
    expect(api.read).toHaveBeenCalledWith(pages.email, undefined)
    expect(screen.getByRole('button', { name: 'Email' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Reveal tools' })).toBeTruthy()
  })

  test('Overview opens Email without navigating to Activity', async () => {
    const data = makeOverview()
    data.queue_enabled = true
    data.queue = {
      oldest_seconds: 30,
      checked_at: null,
      counts: {
        pin: { pending: 1, sending: 0, sent: 0, failed: 0, needs_review: 0 },
      },
      reviews: [],
    }
    const api = {
      read: vi.fn(async () => changed(data)),
      prime: vi.fn(),
      submit: vi.fn(),
      download: vi.fn(),
    }
    render(<OrganizerHarness api={api} />)
    await screen.findByRole('heading', { name: 'Draw overview' })

    fireEvent.click(screen.getByRole('button', { name: 'Open email' }))

    await screen.findByRole('heading', { name: 'Campaigns' })
    expect(screen.queryByRole('heading', { name: 'Participant activity' })).toBeNull()
  })

  test('warm overview routes reuse data until a successful submit invalidates the cache', async () => {
    const data = makeOverview()
    data.submissions = { [actions.toggle]: 'toggle-submission' }
    const api = {
      read: vi.fn(async () => changed(data)),
      prime: vi.fn(),
      submit: vi.fn().mockResolvedValue({ destination: ROOT + pages.setup }),
      download: vi.fn(),
    }
    render(<OrganizerHarness api={api} />)
    await screen.findByRole('heading', { name: 'Draw overview' })

    fireEvent.click(screen.getByRole('button', { name: 'Setup' }))
    await screen.findByRole('heading', { name: 'Participant setup' })
    expect(api.read).toHaveBeenCalledTimes(1)
    fireEvent.click(screen.getByRole('button', { name: 'Close registration' }))
    await waitFor(() => expect(api.submit).toHaveBeenCalledOnce())
    fireEvent.click(screen.getByRole('button', { name: 'Overview' }))

    await waitFor(() => expect(api.read).toHaveBeenCalledTimes(2))
    expect(api.read).toHaveBeenLastCalledWith(pages.overview, undefined)
  })

  test('a generic ApiError refreshes the active view and surfaces the original conflict', async () => {
    const initial = makeOverview()
    initial.submissions = { [actions.toggle]: 'toggle-submission' }
    const refreshed = changed(initial)
    refreshed.registration_open = false
    const api = {
      read: vi
        .fn()
        .mockResolvedValueOnce(changed(initial))
        .mockResolvedValueOnce(changed(refreshed)),
      prime: vi.fn(),
      submit: vi.fn().mockRejectedValue(new ApiError('Registration changed.', 409)),
      download: vi.fn(),
    }
    render(<OrganizerHarness api={api} />)
    await screen.findByRole('heading', { name: 'Draw overview' })
    fireEvent.click(screen.getByRole('button', { name: 'Setup' }))
    fireEvent.click(screen.getByRole('button', { name: 'Close registration' }))

    await waitFor(() => expect(api.read).toHaveBeenCalledTimes(2))
    expect(api.read).toHaveBeenLastCalledWith(pages.setup)
    await screen.findByRole('button', { name: 'Open registration' })
    expect(screen.getByRole('alert').textContent).toBe('Registration changed.')
    expect(api.submit.mock.calls[0][1].get('submission_id')).toBe('toggle-submission')
  })

  test('the first snapshot revalidates an initial GET that began before a write', async () => {
    const initialRead = deferred()
    const latest = changed(makeOverview())
    latest.entries[0].status = 'REVEALED'
    latest.counts.revealed_count = 1
    latest.counts.pending_count = 1
    const api = {
      read: vi.fn((path, options) =>
        options?.background ? Promise.resolve(changed(latest)) : initialRead.promise,
      ),
      prime: vi.fn(),
      submit: vi.fn(),
      download: vi.fn(),
    }
    render(<OrganizerHarness api={api} />)
    const source = await waitFor(() => FakeEventSource.instances[0])
    source.emit('snapshot', {
      revisions: INITIAL_REVISIONS,
      server_time: '2026-12-20T10:00:00+00:00',
      session_seconds: 900,
    })

    const unwrapped = await screen.findByText('Unwrapped')
    await waitFor(() =>
      expect(unwrapped.parentElement.querySelector('dd').textContent).toBe('1 / 2'),
    )
    initialRead.resolve(changed(makeOverview()))
    await waitFor(() =>
      expect(unwrapped.parentElement.querySelector('dd').textContent).toBe('1 / 2'),
    )
  })

  test('Email update dots while inactive and reconciles silently while active', async () => {
    const data = makeOverview()
    const api = {
      read: vi.fn(async () => changed(data)),
      prime: vi.fn(),
      submit: vi.fn(),
      download: vi.fn(),
    }
    render(<OrganizerHarness api={api} initialPath={pages.activity} />)
    await screen.findByRole('heading', { name: 'Participant activity' })
    const source = await waitFor(() => FakeEventSource.instances[0])
    source.emit('snapshot', {
      revisions: INITIAL_REVISIONS,
      server_time: '2026-12-20T10:00:00+00:00',
      session_seconds: 900,
    })
    source.emit('update', {
      revisions: { email: 'email-2' },
      server_time: '2026-12-20T10:00:10+00:00',
      session_seconds: 890,
    })

    const emailTab = await screen.findByRole('button', { name: 'Email, update available' })
    fireEvent.click(emailTab)
    await screen.findByRole('heading', { name: 'Campaigns' })
    expect(api.read).toHaveBeenCalledWith(pages.email, { fresh: true })

    source.emit('update', {
      revisions: { email: 'email-3' },
      server_time: '2026-12-20T10:00:20+00:00',
      session_seconds: 880,
    })
    await waitFor(() => expect(api.read).toHaveBeenCalledWith(pages.email, { background: true }))
    expect(screen.getByRole('button', { name: 'Email' })).toBeTruthy()
  })

  test('history navigation performs a fresh read for an unread tab', async () => {
    const data = makeOverview()
    const api = {
      read: vi.fn(async () => changed(data)),
      prime: vi.fn(),
      submit: vi.fn(),
      download: vi.fn(),
    }
    const navigate = vi.fn()
    const signIn = vi.fn()
    const renderOrganizer = (path) => (
      <ApiProvider.Provider value={api}>
        <Organizer
          root={ROOT}
          path={path}
          revision={1}
          login={false}
          navigate={navigate}
          signIn={signIn}
        />
      </ApiProvider.Provider>
    )
    const view = render(renderOrganizer(pages.activity))
    await screen.findByRole('heading', { name: 'Participant activity' })
    const source = await waitFor(() => FakeEventSource.instances[0])
    source.emit('snapshot', {
      revisions: INITIAL_REVISIONS,
      server_time: '2026-12-20T10:00:00+00:00',
      session_seconds: 900,
    })
    source.emit('update', {
      revisions: { overview: 'overview-2' },
      server_time: '2026-12-20T10:00:10+00:00',
      session_seconds: 890,
    })
    await screen.findByRole('button', { name: 'Overview, update available' })

    view.rerender(renderOrganizer(pages.overview))
    await waitFor(() => expect(api.read).toHaveBeenCalledWith(pages.overview, { fresh: true }))
    expect(screen.getByRole('button', { name: 'Overview' })).toBeTruthy()
  })

  test('active tab syncs silently, inactive tabs dot, Refresh is foreground, and expiry signs out', async () => {
    let data = makeOverview()
    data.message = 'Saved organizer notice'
    const api = {
      read: vi.fn(async () => changed(data)),
      prime: vi.fn(),
      submit: vi.fn(),
      download: vi.fn(),
    }
    const signIn = vi.fn()
    render(<OrganizerHarness api={api} signIn={signIn} />)
    await screen.findByRole('heading', { name: 'Draw overview' })
    const source = await waitFor(() => FakeEventSource.instances[0])
    source.emit('snapshot', {
      revisions: INITIAL_REVISIONS,
      server_time: '2026-12-20T10:00:00+00:00',
      session_seconds: 900,
    })

    data = changed(data)
    data.entries[0].status = 'REVEALED'
    data.entries[0].reveal_count = 1
    data.counts.revealed_count = 1
    data.counts.pending_count = 1
    source.emit('update', {
      revisions: {
        overview: 'overview-2',
        activity: 'activity-2',
        actions: 'actions-2',
        'pairing-editor': 'editor-2',
      },
      server_time: '2026-12-20T10:00:10+00:00',
      session_seconds: 890,
    })

    await waitFor(() => expect(screen.getByText('1 / 2')).toBeTruthy())
    expect(screen.getByText('Saved organizer notice')).toBeTruthy()
    expect(api.read).toHaveBeenCalledWith('', { background: true })
    expect(screen.getByRole('button', { name: 'Overview' }).disabled).toBe(false)
    expect(screen.getByRole('button', { name: 'Activity, update available' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Reveal tools, update available' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Email' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Setup' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Reveal day' })).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'Activity, update available' }))
    await screen.findByRole('heading', { name: 'Participant activity' })
    expect(api.read).toHaveBeenCalledWith('/activity', { fresh: true })
    expect(screen.getByRole('button', { name: 'Activity' })).toBeTruthy()

    const reads = api.read.mock.calls.length
    fireEvent.click(screen.getByRole('button', { name: 'Refresh organizer data' }))
    await waitFor(() => expect(api.read).toHaveBeenCalledTimes(reads + 1))
    expect(api.read).toHaveBeenLastCalledWith('/activity', { fresh: true })
    expect(screen.getByText(/Live · Updated/)).toBeTruthy()

    source.emit('session-expired', { server_time: '2026-12-20T10:15:00+00:00' })
    expect(signIn).toHaveBeenCalledOnce()
    expect(source.close).toHaveBeenCalled()
  })

  test('a newer manual Refresh wins over an older background response', async () => {
    let data = makeOverview()
    const backgroundRead = deferred()
    const api = {
      read: vi.fn(async (path, options) => {
        if (options?.background) return backgroundRead.promise
        return changed(data)
      }),
      prime: vi.fn(),
      submit: vi.fn(),
      download: vi.fn(),
    }
    render(<OrganizerHarness api={api} />)
    await screen.findByRole('heading', { name: 'Draw overview' })
    const source = await waitFor(() => FakeEventSource.instances[0])
    source.emit('snapshot', {
      revisions: INITIAL_REVISIONS,
      server_time: '2026-12-20T10:00:00+00:00',
      session_seconds: 900,
    })
    source.emit('update', {
      revisions: { overview: 'overview-2' },
      server_time: '2026-12-20T10:00:10+00:00',
      session_seconds: 890,
    })
    await waitFor(() => expect(api.read).toHaveBeenCalledWith(pages.overview, { background: true }))

    data = changed(data)
    data.entries.forEach((entry) => {
      entry.status = 'REVEALED'
      entry.reveal_count = 1
    })
    data.counts.revealed_count = 2
    data.counts.pending_count = 0
    fireEvent.click(screen.getByRole('button', { name: 'Refresh organizer data' }))
    await waitFor(() => expect(screen.getByText('2 / 2')).toBeTruthy())

    const stale = changed(makeOverview())
    stale.entries[0].status = 'REVEALED'
    stale.counts.revealed_count = 1
    stale.counts.pending_count = 1
    backgroundRead.resolve(stale)
    await waitFor(() =>
      expect(screen.getByText('Unwrapped').parentElement.querySelector('dd').textContent).toBe(
        '2 / 2',
      ),
    )
    await waitFor(() => expect(screen.getByRole('button', { name: 'Overview' })).toBeTruthy())
  })

  test('a stale Refresh failure does not paint an error over a newly active tab', async () => {
    const refreshRead = deferred()
    const api = {
      read: vi.fn((path, options) =>
        options?.fresh ? refreshRead.promise : Promise.resolve(changed(makeOverview())),
      ),
      prime: vi.fn(),
      submit: vi.fn(),
      download: vi.fn(),
    }
    render(<OrganizerHarness api={api} />)
    await screen.findByRole('heading', { name: 'Draw overview' })
    fireEvent.click(screen.getByRole('button', { name: 'Refresh organizer data' }))
    fireEvent.click(screen.getByRole('button', { name: 'Activity' }))
    await screen.findByRole('heading', { name: 'Participant activity' })
    refreshRead.reject(new Error('stale refresh failed'))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Refresh organizer data' }).disabled).toBe(false),
    )
    expect(screen.queryByRole('alert')).toBeNull()
  })

  test('updates on a new tab do not wait behind another tab background read', async () => {
    let data = makeOverview()
    const overviewRead = deferred()
    const api = {
      read: vi.fn(async (path, options) => {
        if (options?.background && path === pages.overview) return overviewRead.promise
        return changed(data)
      }),
      prime: vi.fn(),
      submit: vi.fn(),
      download: vi.fn(),
    }
    render(<OrganizerHarness api={api} />)
    await screen.findByRole('heading', { name: 'Draw overview' })
    const source = await waitFor(() => FakeEventSource.instances[0])
    source.emit('snapshot', {
      revisions: INITIAL_REVISIONS,
      server_time: '2026-12-20T10:00:00+00:00',
      session_seconds: 900,
    })
    source.emit('update', {
      revisions: { overview: 'overview-2' },
      server_time: '2026-12-20T10:00:10+00:00',
      session_seconds: 890,
    })
    await waitFor(() => expect(api.read).toHaveBeenCalledWith(pages.overview, { background: true }))

    fireEvent.click(screen.getByRole('button', { name: 'Activity' }))
    await screen.findByRole('heading', { name: 'Participant activity' })
    data = changed(data)
    data.entries[0].status = 'REVEALED'
    source.emit('update', {
      revisions: { activity: 'activity-2' },
      server_time: '2026-12-20T10:00:11+00:00',
      session_seconds: 889,
    })

    await waitFor(() => expect(api.read).toHaveBeenCalledWith(pages.activity, { background: true }))
    expect(screen.getByText('REVEALED', { exact: true })).toBeTruthy()
    overviewRead.resolve(data)
  })

  test('an inactive newer tab revision survives an older in-flight response', async () => {
    const data = makeOverview()
    const overviewRead = deferred()
    const api = {
      read: vi.fn(async (path, options) => {
        if (options?.background && path === pages.overview) return overviewRead.promise
        return changed(data)
      }),
      prime: vi.fn(),
      submit: vi.fn(),
      download: vi.fn(),
    }
    render(<OrganizerHarness api={api} />)
    await screen.findByRole('heading', { name: 'Draw overview' })
    const source = await waitFor(() => FakeEventSource.instances[0])
    source.emit('snapshot', {
      revisions: INITIAL_REVISIONS,
      server_time: '2026-12-20T10:00:00+00:00',
      session_seconds: 900,
    })
    source.emit('update', {
      revisions: { overview: 'overview-2' },
      server_time: '2026-12-20T10:00:10+00:00',
      session_seconds: 890,
    })
    await waitFor(() => expect(api.read).toHaveBeenCalledWith(pages.overview, { background: true }))

    fireEvent.click(screen.getByRole('button', { name: 'Activity' }))
    await screen.findByRole('heading', { name: 'Participant activity' })
    source.emit('update', {
      revisions: { overview: 'overview-3' },
      server_time: '2026-12-20T10:00:11+00:00',
      session_seconds: 889,
    })
    overviewRead.resolve(changed(data))

    await screen.findByRole('button', { name: 'Overview, update available' })
  })

  test('fresh Pairing Editor tab entry clears a prior guarded stale notice', async () => {
    let editor = makeEditor()
    const overview = makeOverview()
    const api = {
      read: vi.fn(async (path) => changed(path === pages.editor ? editor : overview)),
      prime: vi.fn(),
      submit: vi.fn().mockResolvedValue({ destination: ROOT + pages.editor }),
      download: vi.fn(),
    }
    render(<OrganizerHarness api={api} initialPath={pages.editor} />)
    await screen.findByRole('heading', { name: 'Private pairing editor' }, { timeout: 5000 })
    const source = await waitFor(() => FakeEventSource.instances[0])
    source.emit('snapshot', {
      revisions: INITIAL_REVISIONS,
      server_time: '2026-12-20T10:00:00+00:00',
      session_seconds: 900,
    })
    fireEvent.change(screen.getByRole('combobox', { name: 'Eligible giver' }), {
      target: { value: 'p_001' },
    })
    source.emit('update', {
      revisions: { 'pairing-editor': 'editor-2' },
      server_time: '2026-12-20T10:00:10+00:00',
      session_seconds: 890,
    })
    await screen.findByText(/Live pairing data changed/)

    fireEvent.click(screen.getByRole('button', { name: 'Overview' }))
    await screen.findByRole('heading', { name: 'Draw overview' })
    editor = changed(editor)
    editor.rows[2].recipient = 'Updated Match Three'
    fireEvent.click(screen.getByRole('button', { name: 'Pairing editor, update available' }))
    await screen.findByRole('heading', { name: 'Private pairing editor' }, { timeout: 5000 })

    expect(screen.queryByText(/Live pairing data changed/)).toBeNull()
    expect(api.read).toHaveBeenCalledWith(pages.editor, { fresh: true })
  })

  test('active Settings drafts survive autonomous updates until Refresh', async () => {
    let data = makeSettings()
    const api = {
      read: vi.fn(async () => changed(data)),
      prime: vi.fn(),
      submit: vi.fn(),
      download: vi.fn(),
    }
    render(<OrganizerHarness api={api} initialPath={pages.settings} />)
    await screen.findByRole('heading', { name: 'Event' }, { timeout: 5000 })
    const source = await waitFor(() => FakeEventSource.instances[0])
    source.emit('snapshot', {
      revisions: INITIAL_REVISIONS,
      server_time: '2026-12-20T10:00:00+00:00',
      session_seconds: 900,
    })
    fireEvent.change(screen.getByRole('textbox', { name: 'Event name' }), {
      target: { value: 'Winter Exchange' },
    })
    const reads = api.read.mock.calls.length

    data = makeSettings('Updated by another organizer')
    data.expected_updated_at = '2026-12-20T10:00:10+00:00'
    source.emit('update', {
      revisions: { settings: 'settings-2' },
      server_time: '2026-12-20T10:00:10+00:00',
      session_seconds: 890,
    })

    await waitFor(() =>
      expect(screen.getByRole('alert').textContent).toContain('Live settings data changed'),
    )
    expect(api.read).toHaveBeenCalledTimes(reads)
    expect(screen.getByRole('textbox', { name: 'Event name' }).value).toBe('Winter Exchange')

    fireEvent.click(screen.getByRole('button', { name: 'Refresh organizer data' }))
    await waitFor(() => expect(api.read).toHaveBeenCalledTimes(reads + 1))
    await waitFor(() =>
      expect(screen.getByRole('textbox', { name: 'Event name' }).value).toBe(
        'Updated by another organizer',
      ),
    )
    expect(screen.queryByText(/Live settings data changed/)).toBeNull()
  })

  test('active Pairing Editor drafts survive autonomous updates and Refresh applies later data', async () => {
    let data = makeEditor()
    const api = {
      read: vi.fn(async () => changed(data)),
      prime: vi.fn(),
      submit: vi.fn().mockResolvedValue({ destination: ROOT + pages.editor }),
      download: vi.fn(),
    }
    render(<OrganizerHarness api={api} initialPath={pages.editor} />)
    await screen.findByRole('heading', { name: 'Private pairing editor' })
    const source = await waitFor(() => FakeEventSource.instances[0])
    source.emit('snapshot', {
      revisions: INITIAL_REVISIONS,
      server_time: '2026-12-20T10:00:00+00:00',
      session_seconds: 900,
    })
    fireEvent.change(screen.getByRole('combobox', { name: 'Eligible giver' }), {
      target: { value: 'p_001' },
    })
    fireEvent.click(screen.getByRole('radio', { name: 'Shortlist' }))
    fireEvent.click(screen.getByRole('checkbox', { name: /Member Two/ }))
    const reads = api.read.mock.calls.length

    data = changed(data)
    data.rows[2].recipient = 'Updated Match Three'
    source.emit('update', {
      revisions: { 'pairing-editor': 'editor-2' },
      server_time: '2026-12-20T10:00:10+00:00',
      session_seconds: 890,
    })

    expect(api.read).toHaveBeenCalledTimes(reads)
    await waitFor(() =>
      expect(screen.getByRole('alert').textContent).toContain('Live pairing data changed'),
    )
    expect(screen.getByRole('combobox', { name: 'Eligible giver' }).value).toBe('p_001')
    expect(screen.getByRole('checkbox', { name: /Member Two/ }).checked).toBe(true)

    fireEvent.click(screen.getByRole('button', { name: 'Refresh organizer data' }))
    await waitFor(() => expect(api.read).toHaveBeenCalledTimes(reads + 1))
    expect(api.read).toHaveBeenLastCalledWith(pages.editor, { fresh: true })
    expect(screen.queryByText(/Live pairing data changed/)).toBeNull()
    expect(screen.getByRole('combobox', { name: 'Eligible giver' }).value).toBe('p_001')
  })
})
