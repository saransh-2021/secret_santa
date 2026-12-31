// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { ApiProvider } from '../../src/app/providers'
import { actions, routes } from '../../src/app/router'
import { Participant, shouldSkipUnwrap } from '../../src/features/participant/portal'
import { ApiError } from '../../src/shared/api/client'

const request = { arrival_date_label: 'Dec 24' }

function provider(submit, child) {
  return <ApiProvider.Provider value={{ submit }}>{child}</ApiProvider.Provider>
}

function revealForm() {
  fireEvent.change(screen.getByRole('combobox', { name: 'Your name' }), {
    target: { value: 'p_001' },
  })
  fireEvent.change(screen.getByLabelText('Private PIN'), { target: { value: 'secret-pin' } })
  fireEvent.click(screen.getByRole('button', { name: 'Reveal my match' }))
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

test('reveal submits URLSearchParams credentials and maps check-in updates to match status', async () => {
  const match = {
    event: {},
    recipient: { name: 'Recipient', address: 'Delivery address' },
    receipt_visible: true,
    receipt_request: request,
    received: null,
    dispatch_visible: false,
    dispatch_request: request,
    dispatched: null,
    reveal_count: 1,
    draw_id: 'draw-1',
    commitment_prefix: 'commitment',
  }
  const submit = vi
    .fn()
    .mockResolvedValueOnce(match)
    .mockResolvedValueOnce({ message: 'Saved.', purposes: [] })
  render(
    provider(
      submit,
      <Participant
        page={{ draw_ready: true, participants: [{ giver_id: 'p_001', name: 'Test Member' }] }}
        navigate={vi.fn()}
      />,
    ),
  )

  revealForm()
  await screen.findByRole('heading', { name: 'Gift receipt check-in' })
  expect(screen.queryByRole('heading', { name: 'Gift dispatch check-in' })).toBeNull()
  expect(submit.mock.calls[0][0]).toBe(actions.reveal)
  expect(submit.mock.calls[0][1]).toBeInstanceOf(URLSearchParams)
  expect(Object.fromEntries(submit.mock.calls[0][1].entries())).toEqual({
    giver_id: 'p_001',
    pin: 'secret-pin',
  })

  fireEvent.click(screen.getByRole('button', { name: 'Not yet' }))
  await screen.findByText('Not yet', { exact: true })
  const checkInForm = submit.mock.calls[1][1]
  expect(submit.mock.calls[1][0]).toBe(routes.checkInEmail)
  expect(Object.fromEntries(checkInForm.entries())).toEqual({
    giver_id: 'p_001',
    pin: 'secret-pin',
    check_in_purpose: 'receipt',
    answer: 'no',
    confirm: '1',
  })
  expect(screen.getByRole('heading', { name: 'Gift receipt check-in' })).toBeTruthy()
})

test('failed reveal can retry and hiding resets the revealed match and credentials', async () => {
  const match = {
    event: {},
    recipient: { name: 'Recipient', address: 'Delivery address' },
    receipt_visible: true,
    receipt_request: null,
    received: null,
    dispatch_visible: true,
    dispatch_request: null,
    dispatched: null,
    reveal_count: 1,
    draw_id: 'draw-1',
    commitment_prefix: 'commitment',
  }
  const submit = vi
    .fn()
    .mockRejectedValueOnce(new ApiError('Private PIN did not match.', 403))
    .mockResolvedValueOnce(match)
  render(
    provider(
      submit,
      <Participant
        page={{ draw_ready: true, participants: [{ giver_id: 'p_001', name: 'Test Member' }] }}
        navigate={vi.fn()}
      />,
    ),
  )

  revealForm()
  await screen.findByRole('alert')
  expect(screen.getByRole('alert').textContent).toBe('Private PIN did not match.')
  fireEvent.change(screen.getByLabelText('Private PIN'), { target: { value: 'new-pin' } })
  fireEvent.click(screen.getByRole('button', { name: 'Reveal my match' }))

  await screen.findByRole('button', { name: 'Hide match' })
  expect(screen.queryByRole('alert')).toBeNull()
  expect(submit.mock.calls[1][1].get('pin')).toBe('new-pin')
  fireEvent.click(screen.getByRole('button', { name: 'Hide match' }))

  await waitFor(() => expect(screen.getByRole('combobox', { name: 'Your name' }).value).toBe(''))
  expect(screen.getByLabelText('Private PIN').value).toBe('')
})

test.each([
  [{ reveal_count: 1, dispatch_visible: true }, false],
  [
    {
      reveal_count: 3,
      dispatch_visible: false,
      dispatched: null,
      receipt_visible: false,
      received: null,
      thank_you_available: false,
    },
    false,
  ],
  [{ reveal_count: 2, dispatch_visible: true }, true],
])('shouldSkipUnwrap returns %s for %j', (match, expected) => {
  expect(shouldSkipUnwrap(match)).toBe(expected)
})

test('participant portal omits inactive follow-up sections', async () => {
  const match = {
    event: {},
    recipient: { name: 'Recipient', address: 'Delivery address' },
    receipt_visible: false,
    receipt_request: request,
    received: null,
    dispatch_visible: false,
    dispatch_request: request,
    dispatched: null,
    thank_you_available: false,
    reveal_count: 1,
    draw_id: 'draw-1',
    commitment_prefix: 'commitment',
  }
  render(
    provider(
      vi.fn().mockResolvedValue(match),
      <Participant
        page={{ draw_ready: true, participants: [{ giver_id: 'p_001', name: 'Test Member' }] }}
        navigate={vi.fn()}
      />,
    ),
  )

  revealForm()
  await screen.findByRole('button', { name: 'Unwrap your gift' })
  expect(screen.queryByRole('heading', { name: 'Gift receipt check-in' })).toBeNull()
  expect(screen.queryByRole('heading', { name: 'Gift dispatch check-in' })).toBeNull()
  expect(screen.queryByText(/Thank-you from/)).toBeNull()
  expect(document.querySelector('.check-in-stack')).toBeNull()
})
