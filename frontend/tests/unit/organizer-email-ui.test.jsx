// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { Activity } from '../../src/features/organizer/activity'
import { Actions } from '../../src/features/organizer/campaigns/actions'
import { Dashboard } from '../../src/features/organizer/dashboard'
import { Email } from '../../src/features/organizer/email'

afterEach(cleanup)

const base = {
  draw_id: 'draw-1',
  event: { event_title: 'Secret Santa' },
  entries: [{ giver_id: 'p_001', giver_name: 'John Doe', status: 'PENDING' }],
  counts: {},
  registrations: [],
  registration_open: true,
  board: false,
  editor: false,
  relay: false,
  queue_enabled: true,
  queue: null,
  proof: null,
  integrity_ok: true,
  manifest_hash: 'a'.repeat(64),
  submissions: {},
  deliveries: {},
  email_provider: 'local_worker',
  delivery_mode: 'queue',
  provider_label: 'Queue for active worker (SMTP)',
  provider_ready: true,
  provider_note: null,
  worker_checked_at: '2026-12-18T12:00:00+00:00',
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
}

describe('dynamic organizer email UI', () => {
  test('renders the email page header while preserving campaigns', () => {
    render(<Email data={base} submit={vi.fn()} download={vi.fn()} />)

    expect(screen.getByRole('heading', { level: 2, name: 'Email & delivery' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Campaigns' })).toBeTruthy()
  })

  test('actions submit the server-provided queue mode and show progress', () => {
    const data = {
      ...base,
      deliveries: {
        invites: {
          recorded_at: '2026-12-18T12:00:00+00:00',
          queued_count: 2,
          sending_count: 1,
          sent: [],
          failed: ['p_003'],
          skipped_count: 1,
        },
      },
    }
    render(<Email data={data} submit={vi.fn()} download={vi.fn()} />)

    expect(screen.getByRole('option', { name: 'Queue for active worker (SMTP)' }).disabled).toBe(
      false,
    )
    expect(screen.getByText(/Sending · 1 sending · 2 pending/)).toBeTruthy()
    expect(screen.getByText(/1 skipped/)).toBeTruthy()
    fireEvent.change(screen.getByRole('combobox', { name: 'Delivery' }), {
      target: { value: 'queue' },
    })
    expect(screen.getByRole('button', { name: /Queue campaign/ })).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Campaigns' })).toBeTruthy()
    expect(screen.getByRole('option', { name: 'Receipt requests' })).toBeTruthy()
    expect(screen.getByRole('option', { name: 'Reveal Day announcement' })).toBeTruthy()
    expect(screen.getByRole('option', { name: 'Closing thank-you' })).toBeTruthy()
  })

  test('offline registered provider stays enabled with its queue note', () => {
    const note = 'Email requests will remain queued until the worker comes online.'
    render(
      <Email
        data={{
          ...base,
          provider_label: 'Queue for SMTP worker (offline)',
          provider_ready: true,
          provider_note: note,
        }}
        submit={vi.fn()}
        download={vi.fn()}
      />,
    )

    expect(screen.getByRole('option', { name: 'Queue for SMTP worker (offline)' }).disabled).toBe(
      false,
    )
    expect(screen.getByText(note)).toBeTruthy()
  })

  test('inactive provider stays visible but disabled with its note', () => {
    render(
      <Email
        data={{
          ...base,
          provider_label: 'Queue for CLI worker (inactive)',
          provider_ready: false,
          provider_note: 'Start watch-email-requests before queueing.',
        }}
        submit={vi.fn()}
        download={vi.fn()}
      />,
    )

    expect(screen.getByRole('option', { name: 'Queue for CLI worker (inactive)' }).disabled).toBe(
      true,
    )
    expect(screen.getByText('Start watch-email-requests before queueing.')).toBeTruthy()
  })

  test('uncertain email can be marked sent or queued for retry', () => {
    const submit = vi.fn()
    render(
      <Email
        data={{
          ...base,
          queue: {
            counts: {},
            reviews: [
              {
                giver_id: 'p_001',
                kind: 'dispatch_request',
                draw_id: 'draw-1',
              },
            ],
          },
        }}
        submit={submit}
        download={vi.fn()}
      />,
    )

    expect(screen.getByText('Email outcomes need review')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Mark sent' }))
    expect(submit).toHaveBeenCalledOnce()
    expect(submit.mock.calls[0][0]).toBe('/email-review')
    expect(submit.mock.calls[0][1].get('review_action')).toBe('mark_sent')
    expect(submit.mock.calls[0][1].get('giver_id')).toBe('p_001')
  })

  test('Email owns queue health and stale consumer alerts', () => {
    render(
      <Email
        data={{
          ...base,
          worker_stale: true,
          queue: {
            oldest_seconds: 120,
            checked_at: '2026-12-18T12:00:00+00:00',
            counts: {
              pin: {
                pending: 2,
                sending: 1,
                sent: 3,
                failed: 4,
                needs_review: 1,
              },
            },
            reviews: [],
          },
        }}
        submit={vi.fn()}
        download={vi.fn()}
      />,
    )

    expect(screen.getByText('Email requests · Queue for active worker (SMTP)')).toBeTruthy()
    expect(screen.getByText(/Oldest pending: 2 min/)).toBeTruthy()
    expect(screen.getByText(/Worker check-in:/)).toBeTruthy()
    expect(screen.getByText('2 pending')).toBeTruthy()
    expect(screen.getByText('1 need review')).toBeTruthy()
    expect(screen.getByRole('alert').textContent).toContain('waiting for an active consumer')
  })

  test('Actions contains only manual reveal and reset tools', () => {
    render(
      <Actions
        data={{
          ...base,
          worker_stale: true,
          queue: { counts: {}, reviews: [{ giver_id: 'p_001', kind: 'invites' }] },
          deliveries: {
            invites: {
              recorded_at: '2026-12-18T12:00:00+00:00',
              queued_count: 0,
              sending_count: 0,
              sent: [],
              failed: ['p_001'],
              skipped_count: 0,
            },
          },
        }}
        submit={vi.fn()}
        download={vi.fn()}
      />,
    )

    expect(screen.getByRole('heading', { level: 2, name: 'Reveal & check-in tools' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Manual check-in status' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Manual direct reveal' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Reset reveal status' })).toBeTruthy()
    expect(screen.queryByText('Campaigns')).toBeNull()
    expect(screen.queryByText('Email outcomes need review')).toBeNull()
    expect(screen.queryByText(/Email requests ·/)).toBeNull()
    expect(screen.queryByText(/Retry failed/)).toBeNull()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  test('Actions reports when there is no active draw', () => {
    render(<Actions data={{ ...base, draw_id: null }} submit={vi.fn()} />)

    expect(screen.getByRole('status').textContent).toBe('No active draw.')
  })

  test('Activity keeps participant exports and proof without queue health', () => {
    render(
      <Activity
        data={{
          ...base,
          proof: { single_cycle: true },
          counts: { revealed_count: 0 },
        }}
        download={vi.fn()}
      />,
    )

    expect(screen.getByText('Participant activity')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Unrevealed' })).toBeTruthy()
    expect(screen.getByText('Verification details')).toBeTruthy()
    expect(screen.queryByText(/Email requests ·/)).toBeNull()
  })

  test('overview surfaces failed automation before active work', () => {
    render(
      <Dashboard
        data={{
          ...base,
          automation_timeline: [
            ...base.automation_timeline,
            {
              milestone: 'direct_reveal_at',
              label: 'Direct reveal fallback',
              scheduled_at_utc: '2026-12-21T12:30:00Z',
              state: 'failed',
            },
          ],
        }}
        download={vi.fn()}
      />,
    )

    expect(screen.getByText('Direct reveal fallback')).toBeTruthy()
    expect(screen.getByText('failed')).toBeTruthy()
    expect(screen.queryByText('All configured steps complete')).toBeNull()
  })

  test('overview uses dynamic queue label, stale alert, and Email navigation', () => {
    const onOpenEmail = vi.fn()
    render(
      <Dashboard
        data={{
          ...base,
          provider_label: 'Queue for active worker (Outlook)',
          worker_stale: true,
        }}
        onOpenEmail={onOpenEmail}
      />,
    )

    expect(screen.getByText('Email requests · Queue for active worker (Outlook)')).toBeTruthy()
    expect(screen.getByRole('alert').textContent).toContain('waiting for an active consumer')
    expect(screen.getByText('Automation · On')).toBeTruthy()
    expect(screen.getByText('Asia/Kolkata')).toBeTruthy()
    expect(screen.getByText('Reveal reminder')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Open email' }))
    expect(onOpenEmail).toHaveBeenCalledOnce()
  })
})
