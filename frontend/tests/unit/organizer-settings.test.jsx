// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { Settings } from '../../src/features/organizer/settings'
import { actions } from '../../src/features/organizer/routes'

const values = {
  email_worker_poll_seconds: 60,
  event_name: 'Secret Santa',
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
  dispatch_email_max_age_seconds: 604800,
  receipt_email_max_age_seconds: 604800,
  receipt_min_dispatched_percent: 30,
  pin_recovery_minutes: 60,
  recovery_email_cooldown_seconds: 300,
  recovery_ip_max_requests: 10,
}

afterEach(cleanup)

function data(environment = 'test') {
  return {
    environment,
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
      Object.entries(values).map(([name, value]) => [
        name,
        { value, default: value, is_default: true },
      ]),
    ),
    submissions: { [actions.settings]: 'settings-token' },
  }
}

describe('organizer settings', () => {
  test('renders the event and runtime settings page header', () => {
    render(<Settings data={data()} submit={vi.fn()} />)

    expect(screen.getByRole('heading', { level: 2, name: 'Event & runtime settings' })).toBeTruthy()
  })

  test('reports dirty settings drafts for live-update protection', () => {
    const onDraftChange = vi.fn()
    render(<Settings data={data()} submit={vi.fn()} onDraftChange={onDraftChange} />)

    expect(onDraftChange).toHaveBeenLastCalledWith(false)
    fireEvent.change(screen.getByLabelText('Event name'), {
      target: { value: 'Winter Exchange' },
    })
    expect(onDraftChange).toHaveBeenLastCalledWith(true)
  })

  test('configures event dates and the complete automated schedule', () => {
    const submit = vi.fn()
    render(<Settings data={data()} submit={submit} />)

    expect(screen.getByLabelText('Arrive-by date').type).toBe('date')
    expect(screen.getByLabelText('Automated lifecycle').type).toBe('checkbox')
    expect(screen.getByLabelText('Event timezone').value).toBe('UTC')
    const milestoneLabels = [
      'Draw and invitations',
      'Reveal reminder',
      'Direct reveal fallback',
      'Dispatch request',
      'Dispatch reminder',
      'Receipt request',
      'Receipt reminder',
      'Reveal Day announcement',
      'Closing thank-you',
    ]
    for (const label of milestoneLabels) {
      expect(screen.getByLabelText(label).type).toBe('datetime-local')
    }

    fireEvent.change(screen.getByLabelText('Draw and invitations'), {
      target: { value: '2027-12-10T18:00' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save settings' }))
    expect(submit.mock.calls[0][1].get('draw_at')).toBe('2027-12-10T18:00')
  })

  test('uses typed controls and submits only changed runtime values', () => {
    const submit = vi.fn()
    render(<Settings data={data()} submit={submit} />)

    expect(screen.queryByRole('button', { name: /Use default for/ })).toBeNull()
    expect(screen.getByRole('button', { name: 'Restore defaults' }).disabled).toBe(true)
    expect(screen.getByRole('button', { name: 'Save settings' }).disabled).toBe(true)
    fireEvent.change(screen.getByLabelText('Event name'), {
      target: { value: 'Winter Exchange' },
    })
    expect(screen.getByRole('button', { name: 'Restore defaults' }).disabled).toBe(false)
    const save = screen.getByRole('button', { name: 'Save settings' })
    expect(save.disabled).toBe(false)
    fireEvent.click(save)

    expect(submit).toHaveBeenCalledOnce()
    expect(submit.mock.calls[0][0]).toBe(actions.settings)
    const form = submit.mock.calls[0][1]
    expect(form.get('expected_updated_at')).toBe('')
    expect(form.get('event_name')).toBe('Winter Exchange')
    expect(form.get('confirmed_environment')).toBeNull()
  })

  test('restores selected values through grouped choices without sending changes yet', () => {
    const submit = vi.fn()
    const custom = data()
    custom.settings.event_name = {
      value: 'Winter Exchange',
      default: 'Secret Santa',
      is_default: false,
    }
    custom.settings.event_budget = {
      value: '750.00',
      default: '500',
      is_default: false,
    }
    render(<Settings data={custom} submit={submit} />)

    fireEvent.click(screen.getByRole('button', { name: 'Restore defaults' }))
    expect(screen.getByRole('dialog', { name: 'Restore defaults' })).toBeTruthy()
    expect(screen.getByRole('checkbox', { name: 'All custom settings' })).toBeTruthy()
    expect(screen.getByRole('checkbox', { name: 'Select Event settings' })).toBeTruthy()
    expect(screen.getByRole('checkbox', { name: 'Restore Event name' })).toBeTruthy()
    expect(screen.getByText('Winter Exchange')).toBeTruthy()
    expect(screen.getByText('Secret Santa', { selector: '.organizer-reset-default' })).toBeTruthy()
    fireEvent.click(screen.getByRole('checkbox', { name: 'Restore Event name' }))
    fireEvent.click(screen.getByRole('button', { name: 'Restore selected' }))

    expect(screen.getByLabelText('Event name').value).toBe('Secret Santa')
    expect(screen.getByLabelText('Gift budget').value).toBe('750.00')
    expect(submit).not.toHaveBeenCalled()
    expect(screen.getByRole('button', { name: 'Save settings' }).disabled).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: 'Save settings' }))

    const form = submit.mock.calls[0][1]
    expect(form.get('event_name')).toBeNull()
    expect(form.get('reset_name')).toBe('event_name')
    expect(form.getAll('reset_name')).not.toContain('event_budget')
  })

  test('can select every custom setting at once', () => {
    const custom = data()
    custom.settings.event_name = {
      value: 'Winter Exchange',
      default: 'Secret Santa',
      is_default: false,
    }
    custom.settings.event_budget = {
      value: '750.00',
      default: '500',
      is_default: false,
    }
    render(<Settings data={custom} submit={vi.fn()} />)

    fireEvent.click(screen.getByRole('button', { name: 'Restore defaults' }))
    fireEvent.click(screen.getByRole('checkbox', { name: 'All custom settings' }))
    expect(screen.getByRole('checkbox', { name: 'Restore Event name' }).checked).toBe(true)
    expect(screen.getByRole('checkbox', { name: 'Restore Gift budget' }).checked).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: 'Restore selected' }))

    expect(screen.getByLabelText('Event name').value).toBe('Secret Santa')
    expect(screen.getByLabelText('Gift budget').value).toBe('500')
  })

  test('clears an optional date by restoring its built-in default', () => {
    const submit = vi.fn()
    const custom = data()
    custom.settings.dispatch_date = {
      value: '2026-12-15',
      default: null,
      is_default: false,
    }
    render(<Settings data={custom} submit={submit} />)

    fireEvent.change(screen.getByLabelText('Dispatch date'), { target: { value: '' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save settings' }))

    const form = submit.mock.calls[0][1]
    expect(form.get('dispatch_date')).toBeNull()
    expect(form.get('reset_name')).toBe('dispatch_date')
  })

  test('requires an explicit LIVE confirmation before saving', () => {
    const submit = vi.fn()
    render(<Settings data={data('live')} submit={submit} />)

    fireEvent.change(screen.getByLabelText('Event name'), {
      target: { value: 'Winter Exchange' },
    })
    const save = screen.getByRole('button', { name: 'Save settings' })
    expect(save.disabled).toBe(true)
    fireEvent.change(screen.getByLabelText('Type LIVE to confirm'), {
      target: { value: 'live' },
    })
    expect(save.disabled).toBe(false)
    fireEvent.click(save)
    expect(submit.mock.calls[0][1].get('confirmed_environment')).toBe('live')
  })
})
