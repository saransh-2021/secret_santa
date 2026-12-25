// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { ApiProvider } from '../../src/app/providers'
import { routes } from '../../src/app/router'
import { Recovery } from '../../src/features/recovery/recovery'

const TOKEN_ROUTES = [routes.recover, routes.dispatch, routes.receipt, routes.checkInEmail]

afterEach(cleanup)

function renderRecovery(submit) {
  return render(
    <ApiProvider.Provider value={{ submit }}>
      <Recovery
        path={routes.checkInEmail}
        token="combined-token"
        page={{ event: {}, purposes: ['dispatch', 'receipt'] }}
      />
    </ApiProvider.Provider>,
  )
}

test('combined link renders receipt first and keeps sections independent', async () => {
  const submit = vi.fn().mockResolvedValue({ message: 'Saved.', purposes: ['dispatch'] })
  renderRecovery(submit)

  const receipt = screen.getByRole('heading', { name: 'Gift receipt check-in' })
  const dispatch = screen.getByRole('heading', { name: 'Gift dispatch check-in' })
  expect(receipt.compareDocumentPosition(dispatch) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  expect(screen.queryByLabelText('Gift update')).toBeNull()

  fireEvent.click(screen.getByRole('button', { name: 'Received!' }))
  const dialog = screen.getByRole('dialog', { name: 'Thank your Secret Santa' })
  fireEvent.click(within(dialog).getByRole('button', { name: 'Submit thank-you' }))
  await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
  expect(screen.getByRole('heading', { name: 'Gift receipt check-in' })).toBeTruthy()
  await screen.findByText('Received', { exact: true })
  expect(screen.getByRole('heading', { name: 'Gift dispatch check-in' })).toBeTruthy()
  expect(screen.queryByText(/all caught up/i)).toBeNull()
})

test('Not yet remains actionable while positive dispatch completes only its section', async () => {
  const submit = vi
    .fn()
    .mockResolvedValueOnce({ message: 'Not yet saved.', purposes: ['receipt', 'dispatch'] })
    .mockResolvedValueOnce({ message: 'Saved.', purposes: ['receipt'] })
  renderRecovery(submit)

  const receiptSection = screen
    .getByRole('heading', { name: 'Gift receipt check-in' })
    .closest('section')
  fireEvent.click(within(receiptSection).getByRole('button', { name: 'Not yet' }))
  await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
  expect(screen.getByRole('heading', { name: 'Gift receipt check-in' })).toBeTruthy()

  fireEvent.click(screen.getByRole('button', { name: 'Dispatched!' }))
  const dialog = screen.getByRole('dialog', { name: 'Confirm dispatch' })
  fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm dispatch' }))
  await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(2))
  expect(screen.getByRole('heading', { name: 'Gift dispatch check-in' })).toBeTruthy()
  await screen.findByText('Dispatched', { exact: true })
  expect(screen.getByRole('heading', { name: 'Gift receipt check-in' })).toBeTruthy()
  expect(screen.queryByText(/all caught up/i)).toBeNull()
})

test.each(TOKEN_ROUTES)('%s requires an email-link token before rendering actions', (path) => {
  render(
    <ApiProvider.Provider value={{ submit: vi.fn() }}>
      <Recovery path={path} token="" page={{ purposes: [] }} />
    </ApiProvider.Provider>,
  )

  expect(screen.getByRole('alert').textContent).toContain('original email link')
  expect(screen.queryByRole('button')).toBeNull()
})

test('PIN redemption submits the token and no email field', async () => {
  const submit = vi.fn().mockResolvedValue({ pin: '123456' })
  render(
    <ApiProvider.Provider value={{ submit }}>
      <Recovery path={routes.recover} token="recovery-token" page={{}} />
    </ApiProvider.Provider>,
  )

  fireEvent.click(screen.getByRole('button', { name: 'Recover PIN' }))
  await screen.findByText('123456')
  expect(submit.mock.calls[0][0]).toBe(routes.recover)
  expect(Object.fromEntries(submit.mock.calls[0][1].entries())).toEqual({
    token: 'recovery-token',
  })
})

test.each([
  [routes.dispatch, 'dispatch_token', 'Confirm not yet', false],
  [routes.receipt, 'receipt_token', 'Confirm not yet', false],
])('%s serializes its token and current confirmation choice', async (path, tokenField, action) => {
  const submit = vi.fn().mockResolvedValue({ message: 'Saved.' })
  render(
    <ApiProvider.Provider value={{ submit }}>
      <Recovery path={path} token="check-in-token" page={{ choice: false }} />
    </ApiProvider.Provider>,
  )

  fireEvent.click(screen.getByRole('button', { name: action }))
  await screen.findByRole('status')
  expect(submit.mock.calls[0][0]).toBe(path)
  expect(Object.fromEntries(submit.mock.calls[0][1].entries())).toEqual({
    [tokenField]: 'check-in-token',
    confirm: '1',
  })
})

test.each([
  [routes.dispatch, 'dispatch_token'],
  [routes.receipt, 'receipt_token'],
])('%s uses the renewable flag to replace confirmation with resend', async (path, tokenField) => {
  const submit = vi.fn().mockResolvedValue({ message: 'Renewed.' })
  render(
    <ApiProvider.Provider value={{ submit }}>
      <Recovery path={path} token="expired-token" page={{}} renewable />
    </ApiProvider.Provider>,
  )

  fireEvent.click(screen.getByRole('button', { name: 'Renew link' }))
  await screen.findByRole('status')
  expect(Object.fromEntries(submit.mock.calls[0][1].entries())).toEqual({
    [tokenField]: 'expired-token',
    resend: '1',
  })
})

test('combined renewal submits the combined token as resend instead of rendering checks', async () => {
  const submit = vi.fn().mockResolvedValue({ message: 'Renewed.' })
  render(
    <ApiProvider.Provider value={{ submit }}>
      <Recovery
        path={routes.checkInEmail}
        token="combined-token"
        page={{ purposes: ['dispatch', 'receipt'] }}
        renewable
      />
    </ApiProvider.Provider>,
  )

  expect(screen.queryByRole('heading', { name: 'Gift receipt check-in' })).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: 'Renew link' }))
  await screen.findByRole('status')
  expect(submit.mock.calls[0][1]).toBeInstanceOf(FormData)
  expect(Object.fromEntries(submit.mock.calls[0][1].entries())).toEqual({
    check_in_token: 'combined-token',
    resend: '1',
  })
})

test.each([
  [routes.forgot, 'Send PIN recovery link'],
  [routes.resend, 'Resend dispatch email'],
  [routes.resendReceipt, 'Resend receipt email'],
  [routes.resendCheckIn, 'Resend check-in email'],
])('%s dispatches an email-only recovery form', async (path, action) => {
  const submit = vi.fn().mockResolvedValue({ message: 'Sent.' })
  render(
    <ApiProvider.Provider value={{ submit }}>
      <Recovery path={path} page={{}} />
    </ApiProvider.Provider>,
  )

  fireEvent.change(screen.getByRole('textbox', { name: 'Registered email' }), {
    target: { value: 'member@example.test' },
  })
  fireEvent.click(screen.getByRole('button', { name: action }))
  await screen.findByRole('status')
  expect(submit.mock.calls[0][0]).toBe(path)
  expect(Object.fromEntries(submit.mock.calls[0][1].entries())).toEqual({
    email: 'member@example.test',
  })
})
