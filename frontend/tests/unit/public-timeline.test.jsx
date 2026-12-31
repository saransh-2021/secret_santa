// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { App } from '../../src/app/App'
import { ApiProvider } from '../../src/app/providers'
import { routes } from '../../src/app/router'

afterEach(cleanup)

const exchangeStages = [
  { stage: 'registration', label: 'Registration', state: 'completed' },
  { stage: 'matching', label: 'Match & Unwrap', state: 'completed' },
  { stage: 'dispatch', label: 'Send Gift', state: 'current' },
  { stage: 'delivery', label: 'Receive Gift', state: 'upcoming' },
  { stage: 'reveal_day', label: 'Reveal Day', state: 'upcoming' },
]

const portal = {
  event: {
    event_title: 'Winter Exchange 2027',
    budget_label: '₹750',
    dispatch_date_label: 'Dec 15th',
    arrival_date_label: 'Dec 19th',
    reveal_date_label: 'Dec 22nd',
  },
  message: null,
  participants: [],
  registration_open: true,
  draw_ready: false,
  registered_count: 4,
  event_timezone: 'Asia/Kolkata',
  registration_closes_at_utc: '2027-12-10T12:30:00Z',
  registration_closes_label: 'Dec 10th at 18:00 Asia/Kolkata',
  exchange_stages: exchangeStages,
  timeline: [
    {
      milestone: 'draw_at',
      label: 'Draw and invitations',
      scheduled_at_utc: '2027-12-10T12:30:00Z',
      state: 'completed',
    },
    {
      milestone: 'reveal_reminder_at',
      label: 'Reveal reminder',
      scheduled_at_utc: '2027-12-11T12:30:00Z',
      state: 'active',
    },
    {
      milestone: 'direct_reveal_at',
      label: 'Direct reveal fallback',
      scheduled_at_utc: '2027-12-12T12:30:00Z',
      state: 'upcoming',
    },
  ],
}

describe('public event timeline', () => {
  test('shows all event dates, registration cutoff, and milestone states', async () => {
    render(
      <ApiProvider.Provider value={{ read: vi.fn().mockResolvedValue(portal) }}>
        <App path={routes.home} revision={0} navigate={vi.fn()} />
      </ApiProvider.Provider>,
    )

    await waitFor(() => expect(screen.getByText('Winter Exchange 2027')).toBeTruthy())
    expect(screen.getByText('Arrive by')).toBeTruthy()
    expect(screen.getByText('Dec 19th')).toBeTruthy()
    expect(screen.getByText(/Dec 10th at 18:00 Asia\/Kolkata/)).toBeTruthy()
    expect(screen.getByText('Draw and invitations')).toBeTruthy()
    expect(screen.getByText('Completed')).toBeTruthy()
    expect(screen.getByText('Active')).toBeTruthy()
    expect(screen.getByText('Upcoming')).toBeTruthy()
  })

  test.each([routes.home, routes.register])(
    'shows exchange stages without an optional automation timeline on %s',
    async (path) => {
      const { container } = render(
        <ApiProvider.Provider
          value={{ read: vi.fn().mockResolvedValue({ ...portal, timeline: [] }) }}
        >
          <App path={path} revision={0} navigate={vi.fn()} />
        </ApiProvider.Provider>,
      )

      const rail = await screen.findByLabelText('Exchange stages')
      expect(container.querySelector('.public-header')?.classList.contains('max-w-5xl')).toBe(true)
      expect(container.querySelector('.public-sheet')?.classList.contains('max-w-5xl')).toBe(true)
      const items = Array.from(rail.querySelectorAll('.exchange-stage-item'))
      const endConnectors = Array.from(items, (item) =>
        item.querySelector('.exchange-stage-line-after'),
      )
      expect(endConnectors).toHaveLength(5)
      expect(
        endConnectors.filter((connector) => connector.dataset.connector === 'tail'),
      ).toHaveLength(0)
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
      expect(items[2].getAttribute('aria-current')).toBe('step')
      expect(items[2].querySelector('.exchange-stage-dot-current')).toBeTruthy()
      expect(container.querySelector('.public-timeline')).toBeNull()
    },
  )

  test('shows link exchange stages on a signed check-in route', async () => {
    const submit = vi.fn().mockResolvedValue({
      event: portal.event,
      exchange_stages: exchangeStages,
      message: null,
      purposes: [],
    })
    render(
      <ApiProvider.Provider value={{ submit }}>
        <App path={routes.checkInEmail} token="combined-token" revision={0} navigate={vi.fn()} />
      </ApiProvider.Provider>,
    )

    const rail = await screen.findByLabelText('Exchange stages')
    expect(rail.querySelectorAll('.exchange-stage-item')).toHaveLength(5)
    expect(submit).toHaveBeenCalledWith(
      routes.checkInEmail,
      new URLSearchParams({ check_in_token: 'combined-token' }),
    )
  })
})
