// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { Gift } from '../../src/features/participant/gift'

const recipient = {
  name: 'johndoe',
  email: 'johndoe@example.com',
  address: 'Delivery address',
  phone: '555-0100',
  interests: 'Puzzles',
  please_avoid: 'Perfume',
}

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

test('delivery details are not displayed before unwrapping', async () => {
  render(<Gift recipient={recipient} />)

  expect(screen.queryByText('Delivery address')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: /unwrap/i }))
  expect(await screen.findByText('Delivery address')).toBeTruthy()
})

test('an initially open gift renders organized recipient details immediately', () => {
  render(<Gift recipient={recipient} initiallyOpen />)

  expect(screen.queryByRole('button', { name: /unwrap/i })).toBeNull()
  const preferences = screen
    .getByRole('heading', { name: 'What they like' })
    .closest('.recipient-group')
  const delivery = screen
    .getByRole('heading', { name: 'Where to ship' })
    .closest('.recipient-group')
  expect(within(preferences).queryByRole('button')).toBeNull()
  expect(within(delivery).getByRole('button', { name: 'Copy address' })).toBeTruthy()
  expect(within(delivery).getByRole('button', { name: 'Copy email' })).toBeTruthy()
  expect(within(delivery).getByRole('button', { name: 'Copy phone' })).toBeTruthy()
})

test('does not render copy controls for empty delivery fields', () => {
  render(<Gift recipient={{ ...recipient, email: '', phone: '' }} initiallyOpen />)

  expect(screen.getByRole('button', { name: 'Copy address' })).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Copy email' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Copy phone' })).toBeNull()
})

test('calls onOpened after the unwrap animation finishes', async () => {
  vi.useFakeTimers()
  const onOpened = vi.fn()
  render(<Gift recipient={recipient} onOpened={onOpened} />)

  fireEvent.click(screen.getByRole('button', { name: /unwrap/i }))
  await act(async () => vi.advanceTimersByTimeAsync(400))

  expect(onOpened).toHaveBeenCalledTimes(1)
  expect(screen.getByText('Delivery address')).toBeTruthy()
})

test('copies only the selected delivery field and resets confirmation after 2000ms', async () => {
  vi.useFakeTimers()
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } })
  render(<Gift recipient={{ ...recipient, address: '221B Baker St' }} initiallyOpen />)

  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Copy address' }))
    await Promise.resolve()
  })

  expect(writeText).toHaveBeenCalledWith('221B Baker St')
  expect(screen.getByRole('button', { name: 'Copied address' })).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Copy email' })).toBeTruthy()

  await act(async () => vi.advanceTimersByTimeAsync(2000))

  expect(screen.getByRole('button', { name: 'Copy address' })).toBeTruthy()
})
