// @vitest-environment jsdom
import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, test, vi } from 'vitest'
import { Activity } from '../../src/features/organizer/activity'
import { Actions } from '../../src/features/organizer/campaigns/actions'
import { actions, reportOptions } from '../../src/features/organizer/routes'

function data() {
  return {
    draw_id: 'draw-1',
    entries: [
      {
        giver_id: 'p_001',
        giver_name: 'Member One',
        giver_email: 'member1@example.com',
        status: 'PENDING',
        dispatched: null,
        dispatched_at: null,
        received: false,
        received_at: '2026-12-20T10:00:00+00:00',
        reveal_count: 0,
        first_revealed_at: null,
        last_revealed_at: null,
      },
      {
        giver_id: 'p_002',
        giver_name: 'Member Two',
        giver_email: 'member2@example.com',
        status: 'PENDING',
        dispatched: true,
        dispatched_at: '2026-12-20T11:00:00+00:00',
        received: null,
        received_at: null,
        reveal_count: 0,
        first_revealed_at: null,
        last_revealed_at: null,
      },
    ],
    deliveries: {},
    counts: {
      dispatched_yes_count: 1,
      received_yes_count: 0,
      received_no_count: 1,
    },
    receipt_min_dispatched_percent: 50,
    receipt_required_dispatched: 1,
    queue_enabled: false,
    queue: null,
    proof: null,
    email_provider: 'local_worker',
    delivery_mode: 'queue',
    provider_label: 'Local worker',
    provider_ready: true,
    provider_note: null,
    worker_stale: false,
  }
}

describe('manual organizer check-in controls', () => {
  test('activity supports inline save and cancel without extra defaults', () => {
    const submit = vi.fn()
    render(<Activity data={data()} download={vi.fn()} submit={submit} />)

    fireEvent.click(screen.getByRole('button', { name: 'Edit dispatched status for p_001' }))
    fireEvent.change(screen.getByRole('combobox', { name: 'Dispatched status for p_001' }), {
      target: { value: 'yes' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save dispatched status for p_001' }))

    expect(submit).toHaveBeenCalledTimes(1)
    const [path, form] = submit.mock.calls[0]
    expect(path).toBe(actions.checkInStatus)
    expect(form.get('draw_id')).toBe('draw-1')
    expect(form.get('giver_id')).toBe('p_001')
    expect(form.get('purpose')).toBe('dispatch')
    expect(form.get('status_value')).toBe('yes')
    expect(form.get('return_to')).toBe('activity')

    submit.mockClear()
    fireEvent.click(screen.getByRole('button', { name: 'Edit received status for p_001' }))
    fireEvent.change(screen.getByRole('combobox', { name: 'Received status for p_001' }), {
      target: { value: 'unanswered' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Cancel received status for p_001' }))

    expect(submit).not.toHaveBeenCalled()
    expect(screen.queryByRole('combobox', { name: 'Received status for p_001' })).toBeNull()
    expect(screen.getByText('No')).toBeTruthy()
  })

  test('actions form shows current status and submits manual state', () => {
    const submit = vi.fn()
    render(<Actions data={data()} download={vi.fn()} submit={submit} />)

    fireEvent.change(screen.getByLabelText('Participant for check-in status'), {
      target: { value: 'p_002' },
    })
    fireEvent.change(screen.getByLabelText('Check-in purpose'), {
      target: { value: 'receipt' },
    })
    expect(screen.getByText('Current: Unanswered')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('New check-in status'), {
      target: { value: 'no' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save check-in status' }))

    const [path, form] = submit.mock.calls[0]
    expect(path).toBe(actions.checkInStatus)
    expect(form.get('draw_id')).toBe('draw-1')
    expect(form.get('giver_id')).toBe('p_002')
    expect(form.get('purpose')).toBe('receipt')
    expect(form.get('status_value')).toBe('no')
    expect(form.get('return_to')).toBe('actions')
  })
})

test('manual status data unlocks dispatch and receipt exports', () => {
  expect(
    reportOptions({}, [{ dispatched: false, received: null }]).map((option) => option.label),
  ).toEqual(['Undispatched', 'Unrevealed'])
  expect(
    reportOptions({}, [{ dispatched: null, received: true }]).map((option) => option.label),
  ).toEqual(['Unreceived', 'Unrevealed'])
})
