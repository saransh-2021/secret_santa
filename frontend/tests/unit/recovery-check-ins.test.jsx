// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { ApiProvider } from '../../src/app/providers'
import { routes } from '../../src/app/router'
import { Recovery } from '../../src/features/recovery/recovery'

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
  const receiptSection = screen
    .getByRole('heading', { name: 'Gift receipt check-in' })
    .closest('section')
  await vi.waitFor(() =>
    expect(within(receiptSection).queryByRole('button', { name: 'Received!' })).toBeNull(),
  )
  expect(screen.getByRole('heading', { name: 'Gift dispatch check-in' })).toBeTruthy()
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
  const dispatchSection = screen
    .getByRole('heading', { name: 'Gift dispatch check-in' })
    .closest('section')
  await vi.waitFor(() =>
    expect(within(dispatchSection).queryByRole('button', { name: 'Dispatched!' })).toBeNull(),
  )
  expect(screen.getByRole('heading', { name: 'Gift receipt check-in' })).toBeTruthy()
})
