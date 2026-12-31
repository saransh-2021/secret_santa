// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { ApiProvider } from '../../src/app/providers'
import { CheckIn } from '../../src/features/dispatch/check-in'
import { Participant } from '../../src/features/participant/portal'
import { ThankYouDialog } from '../../src/features/participant/thank-you-dialog'
import { Recovery } from '../../src/features/recovery/recovery'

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

test('completed combined-link updates stay visible without the caught-up state', async () => {
  const submit = vi
    .fn()
    .mockResolvedValueOnce({ message: 'Receipt saved.', purposes: ['dispatch'] })
    .mockResolvedValueOnce({ message: 'Dispatch saved.', purposes: [] })
  render(
    provider(
      { submit },
      <Recovery
        path="/check-in-confirm"
        token="combined-token"
        page={{ purposes: ['receipt', 'dispatch'], message: 'Choose the gift update to submit.' }}
      />,
    ),
  )

  fireEvent.click(screen.getByRole('button', { name: 'Received!' }))
  fireEvent.click(
    within(screen.getByRole('dialog', { name: 'Thank your Secret Santa' })).getByRole('button', {
      name: 'Submit thank-you',
    }),
  )
  await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
  expect(screen.getByRole('heading', { name: 'Gift receipt check-in' })).toBeTruthy()
  await screen.findByText('Received', { exact: true })
  expect(screen.getByRole('heading', { name: 'Gift dispatch check-in' })).toBeTruthy()

  fireEvent.click(screen.getByRole('button', { name: 'Dispatched!' }))
  fireEvent.click(
    within(screen.getByRole('dialog', { name: 'Confirm dispatch' })).getByRole('button', {
      name: 'Confirm dispatch',
    }),
  )
  await vi.waitFor(() => expect(submit).toHaveBeenCalledTimes(2))
  expect(screen.getByRole('heading', { name: 'Gift receipt check-in' })).toBeTruthy()
  expect(screen.getByRole('heading', { name: 'Gift dispatch check-in' })).toBeTruthy()
  await screen.findByText('Received', { exact: true })
  await screen.findByText('Dispatched', { exact: true })
  expect(screen.queryByText(/all caught up/i)).toBeNull()
})

test('reopened completed link shows only the caught-up state', () => {
  render(
    provider(
      { submit: vi.fn() },
      <Recovery
        path="/check-in-confirm"
        token="completed-token"
        page={{
          purposes: [],
          message: "You're all caught up. There are no pending requests from the organizer.",
        }}
      />,
    ),
  )

  expect(screen.getByText(/all caught up/i)).toBeTruthy()
  expect(screen.queryByText('Gift receipt check-in')).toBeNull()
  expect(screen.queryByText('Gift dispatch check-in')).toBeNull()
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
    target: {
      files: [pngFile('large-one.png', 6 * 1024 * 1024), pngFile('large-two.png', 5 * 1024 * 1024)],
    },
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

test('invalid photo replacement rolls back while preserving the previous valid selection', () => {
  const first = pngFile('first.png')
  const second = pngFile('second.png')
  const createObjectURL = vi
    .fn()
    .mockReturnValueOnce('blob:first')
    .mockReturnValueOnce('blob:second')
  const revokeObjectURL = vi.fn()
  vi.stubGlobal('URL', { ...URL, createObjectURL, revokeObjectURL })
  render(<ThankYouDialog busy={false} error={undefined} onCancel={vi.fn()} onSubmit={vi.fn()} />)
  const dialog = screen.getByRole('dialog', { name: 'Thank your Secret Santa' })
  const input = within(dialog).getByLabelText('Add photos')

  fireEvent.change(input, { target: { files: [first, second] } })
  fireEvent.change(input, {
    target: { files: [pngFile('one.png'), pngFile('two.png'), pngFile('three.png')] },
  })

  expect(within(dialog).getByRole('alert').textContent).toContain('at most 2')
  expect(within(dialog).getAllByRole('img')).toHaveLength(2)
  expect(createObjectURL).toHaveBeenCalledTimes(2)
  expect(revokeObjectURL).not.toHaveBeenCalled()
  expect(within(dialog).getByRole('button', { name: 'Submit thank-you' }).disabled).toBe(true)
})

test('replacing and unmounting photos revokes their current object URLs', () => {
  const createObjectURL = vi
    .fn()
    .mockReturnValueOnce('blob:first')
    .mockReturnValueOnce('blob:replacement')
  const revokeObjectURL = vi.fn()
  vi.stubGlobal('URL', { ...URL, createObjectURL, revokeObjectURL })
  const view = render(
    <ThankYouDialog busy={false} error={undefined} onCancel={vi.fn()} onSubmit={vi.fn()} />,
  )
  const input = within(screen.getByRole('dialog')).getByLabelText('Add photos')

  fireEvent.change(input, { target: { files: [pngFile('first.png')] } })
  fireEvent.change(input, { target: { files: [pngFile('replacement.png')] } })
  expect(revokeObjectURL).toHaveBeenCalledWith('blob:first')

  view.unmount()
  expect(revokeObjectURL).toHaveBeenCalledWith('blob:replacement')
})

test('thank-you dialog submits its note and selected files in callback payload order', () => {
  const onSubmit = vi.fn()
  const first = pngFile('first.png')
  const second = pngFile('second.png')
  vi.stubGlobal('URL', {
    ...URL,
    createObjectURL: vi.fn().mockReturnValueOnce('blob:first').mockReturnValueOnce('blob:second'),
    revokeObjectURL: vi.fn(),
  })
  render(<ThankYouDialog busy={false} error={undefined} onCancel={vi.fn()} onSubmit={onSubmit} />)
  const dialog = screen.getByRole('dialog', { name: 'Thank your Secret Santa' })
  fireEvent.change(within(dialog).getByLabelText('Thank-you note (optional)'), {
    target: { value: 'Thank you!' },
  })
  fireEvent.change(within(dialog).getByLabelText('Add photos'), {
    target: { files: [first, second] },
  })
  fireEvent.click(within(dialog).getByRole('button', { name: 'Submit thank-you' }))

  expect(onSubmit).toHaveBeenCalledWith({ message: 'Thank you!', files: [first, second] })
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

test('participant portal renders completed dispatch compactly without a thank-you', async () => {
  const match = {
    event: {},
    recipient: { name: 'Recipient', address: 'Address' },
    receipt_visible: false,
    receipt_request: request,
    received: null,
    dispatch_visible: true,
    dispatch_request: request,
    dispatched: true,
    thank_you_available: false,
    reveal_count: 2,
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

  const dispatch = await screen.findByRole('heading', { name: 'Gift dispatch check-in' })
  expect(within(dispatch.closest('section')).getByText('Dispatched', { exact: true })).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Dispatched!' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Not yet' })).toBeNull()
  expect(screen.queryByText(/Target arrival/)).toBeNull()
  expect(screen.queryByText(/all caught up/i)).toBeNull()
})

test('opened thank-you replaces dispatch while receipt remains independent', async () => {
  const match = {
    event: {},
    recipient: { name: 'Recipient', address: 'Address' },
    receipt_visible: true,
    receipt_request: request,
    received: null,
    dispatch_visible: true,
    dispatch_request: request,
    dispatched: true,
    thank_you_available: true,
    reveal_count: 2,
    draw_id: 'draw',
    commitment_prefix: 'abc',
  }
  vi.stubGlobal('URL', {
    ...URL,
    createObjectURL: vi.fn().mockReturnValue('blob:thank-you-photo'),
    revokeObjectURL: vi.fn(),
  })
  const submit = vi
    .fn()
    .mockResolvedValueOnce(match)
    .mockResolvedValueOnce({
      recipient_name: 'Recipient',
      message: 'Loved it!',
      image_ids: ['thank-you-photo'],
    })
  const blob = vi.fn().mockResolvedValue(new Blob(['photo'], { type: 'image/jpeg' }))
  render(
    provider(
      { submit, blob },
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
  expect(receipt).toBeTruthy()
  expect(screen.queryByRole('heading', { name: 'Gift dispatch check-in' })).toBeNull()
  await screen.findByRole('heading', { name: 'Thank-you from Recipient' })
  expect(screen.getByText('Loved it!')).toBeTruthy()
  await screen.findByRole('img')
})

test('first reveal keeps the thank-you and recipient hidden until unwrap completes', async () => {
  const match = {
    event: {},
    recipient: { name: 'Recipient', address: 'Address' },
    receipt_visible: false,
    receipt_request: null,
    received: null,
    dispatch_visible: true,
    dispatch_request: request,
    dispatched: true,
    thank_you_available: true,
    reveal_count: 1,
    draw_id: 'draw',
    commitment_prefix: 'abc',
  }
  const submit = vi
    .fn()
    .mockResolvedValueOnce(match)
    .mockResolvedValueOnce({ recipient_name: 'Recipient', message: 'Loved it!', image_ids: [] })
  render(
    provider(
      { submit, blob: vi.fn() },
      <Participant
        page={{ draw_ready: true, participants: [{ giver_id: 'p_001', name: 'johndoe' }] }}
        navigate={vi.fn()}
      />,
    ),
  )
  fireEvent.change(screen.getByLabelText('Your name'), { target: { value: 'p_001' } })
  fireEvent.change(screen.getByLabelText('Private PIN'), { target: { value: 'secret-pin' } })
  fireEvent.click(screen.getByRole('button', { name: 'Reveal my match' }))

  const unwrap = await screen.findByRole('button', { name: 'Unwrap your gift' })
  expect(screen.queryByText('Recipient', { exact: true })).toBeNull()
  expect(screen.queryByText(/Thank-you from/)).toBeNull()
  fireEvent.click(unwrap)
  expect(screen.queryByText('Recipient', { exact: true })).toBeNull()
  expect(screen.queryByText(/Thank-you from/)).toBeNull()

  await screen.findByRole('heading', { name: 'Recipient' })
  await screen.findByRole('heading', { name: 'Thank-you from Recipient' })
})
