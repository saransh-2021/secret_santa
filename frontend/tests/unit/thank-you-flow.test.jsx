// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { ApiProvider } from '../../src/app/providers'
import { CheckIn } from '../../src/features/dispatch/check-in'
import { Participant } from '../../src/features/participant/portal'

const request = { arrival_date_label: 'Dec 24' }
const credentials = new URLSearchParams({ giver_id: 'p_001', pin: 'secret-pin' })

function provider(api, child) {
  return <ApiProvider.Provider value={api}>{child}</ApiProvider.Provider>
}

function pngFile(name = 'gift.png', size = 10) {
  return new File([new Uint8Array(size)], name, { type: 'image/png' })
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

test('receipt positive opens an irreversible thank-you dialog and submits multipart', async () => {
  const submit = vi.fn().mockResolvedValue({ message: 'Saved.', purposes: [] })
  const onUpdated = vi.fn()
  render(
    provider(
      { submit },
      <CheckIn
        match={{ receipt_visible: true, receipt_request: request, received: null }}
        credentials={credentials}
        purpose="receipt"
        onUpdated={onUpdated}
      />,
    ),
  )

  fireEvent.click(screen.getByRole('button', { name: 'Received!' }))
  const dialog = screen.getByRole('dialog', { name: 'Thank your Secret Santa' })
  expect(within(dialog).getByText(/cannot be edited/i)).toBeTruthy()
  expect(within(dialog).getByText(/loved the gift/i)).toBeTruthy()
  fireEvent.change(within(dialog).getByLabelText('Thank-you note (optional)'), {
    target: { value: 'Loved it!' },
  })
  fireEvent.change(within(dialog).getByLabelText('Add photos'), {
    target: { files: [pngFile()] },
  })
  fireEvent.click(within(dialog).getByRole('button', { name: 'Submit thank-you' }))

  await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
  const [path, form] = submit.mock.calls[0]
  expect(path).toBe('/check-in-confirm')
  expect(form).toBeInstanceOf(FormData)
  expect(form.get('check_in_purpose')).toBe('receipt')
  expect(form.get('thank_you_message')).toBe('Loved it!')
  expect(form.getAll('thank_you_images')).toHaveLength(1)
  expect(onUpdated).toHaveBeenCalledWith('receipt', true)
})

test('thank-you form enforces two photos and ten MiB with removable previews', () => {
  const createObjectURL = vi
    .fn()
    .mockReturnValueOnce('blob:first')
    .mockReturnValueOnce('blob:second')
  const revokeObjectURL = vi.fn()
  vi.stubGlobal('URL', {
    ...URL,
    createObjectURL,
    revokeObjectURL,
  })
  const submit = vi.fn().mockResolvedValue({})
  render(
    provider(
      { submit },
      <CheckIn
        match={{ receipt_visible: true, receipt_request: request, received: null }}
        credentials={credentials}
        purpose="receipt"
      />,
    ),
  )
  fireEvent.click(screen.getByRole('button', { name: 'Received!' }))
  const dialog = screen.getByRole('dialog', { name: 'Thank your Secret Santa' })
  const input = within(dialog).getByLabelText('Add photos')
  fireEvent.change(input, {
    target: { files: [pngFile('one.png'), pngFile('two.png'), pngFile('three.png')] },
  })
  expect(within(dialog).getByRole('alert').textContent).toContain('at most 2')

  fireEvent.change(input, {
    target: { files: [pngFile('large.png', 10 * 1024 * 1024 + 1)] },
  })
  expect(within(dialog).getByRole('alert').textContent).toContain('10 MB')

  fireEvent.change(input, { target: { files: [pngFile('one.png'), pngFile('two.png')] } })
  expect(within(dialog).getAllByRole('img')).toHaveLength(2)
  fireEvent.click(within(dialog).getAllByRole('button', { name: /remove photo/i })[0])
  expect(within(dialog).getAllByRole('img')).toHaveLength(1)
  expect(within(dialog).getByRole('img').getAttribute('src')).toBe('blob:second')
  expect(revokeObjectURL).toHaveBeenCalledWith('blob:first')
  expect(revokeObjectURL).not.toHaveBeenCalledWith('blob:second')
})

test('dispatch positive waits for a small confirmation dialog', async () => {
  const submit = vi.fn().mockResolvedValue({ message: 'Saved.', purposes: [] })
  render(
    provider(
      { submit },
      <CheckIn
        match={{ dispatch_visible: true, dispatch_request: request, dispatched: null }}
        credentials={credentials}
        purpose="dispatch"
      />,
    ),
  )
  fireEvent.click(screen.getByRole('button', { name: 'Dispatched!' }))
  expect(submit).not.toHaveBeenCalled()
  const dialog = screen.getByRole('dialog', { name: 'Confirm dispatch' })
  fireEvent.click(within(dialog).getByRole('button', { name: 'Confirm dispatch' }))
  await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
  expect(submit.mock.calls[0][1].get('check_in_purpose')).toBe('dispatch')
})

test('participant portal renders receipt before independent dispatch and caught-up state', async () => {
  const match = {
    event: {},
    recipient: { name: 'Recipient', address: 'Address' },
    receipt_visible: true,
    receipt_request: request,
    received: true,
    dispatch_visible: true,
    dispatch_request: request,
    dispatched: true,
    reveal_count: 1,
    draw_id: 'draw',
    commitment_prefix: 'abc',
  }
  const submit = vi.fn().mockResolvedValue(match)
  render(
    provider(
      { submit },
      <Participant
        page={{ draw_ready: true, participants: [{ giver_id: 'p_001', name: 'johndoe' }] }}
        navigate={vi.fn()}
      />,
    ),
  )
  fireEvent.change(screen.getByLabelText('Your name'), { target: { value: 'p_001' } })
  fireEvent.change(screen.getByLabelText('Private PIN'), { target: { value: 'secret-pin' } })
  fireEvent.click(screen.getByRole('button', { name: 'Reveal my match' }))

  const receipt = await screen.findByRole('heading', { name: 'Gift receipt check-in' })
  const dispatch = screen.getByRole('heading', { name: 'Gift dispatch check-in' })
  expect(receipt.compareDocumentPosition(dispatch) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  expect(screen.getByText(/all caught up/i)).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Received!' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Dispatched!' })).toBeNull()
})
