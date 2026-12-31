// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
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
  expect(screen.getByRole('heading', { name: 'What they like' })).toBeTruthy()
  expect(screen.getByRole('heading', { name: 'Where to ship' })).toBeTruthy()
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

test('copies the delivery address and confirms the copy', async () => {
  const writeText = vi.fn().mockResolvedValue(undefined)
  vi.stubGlobal('navigator', { ...navigator, clipboard: { writeText } })
  render(<Gift recipient={recipient} initiallyOpen />)

  fireEvent.click(screen.getByRole('button', { name: 'Copy address' }))

  await vi.waitFor(() => expect(writeText).toHaveBeenCalledWith('Delivery address'))
  expect(await screen.findByRole('button', { name: 'Copied' })).toBeTruthy()
})
