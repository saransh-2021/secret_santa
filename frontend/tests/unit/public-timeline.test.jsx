// @vitest-environment jsdom
import { render, screen, waitFor } from '@testing-library/react'
import { describe, expect, test, vi } from 'vitest'
import { App } from '../../src/app/App'
import { ApiProvider } from '../../src/app/providers'
import { routes } from '../../src/app/router'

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
})
