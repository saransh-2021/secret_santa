// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { ApiProvider } from '../../src/app/providers'
import { ApiError } from '../../src/shared/api/client'
import { SantaThankYou } from '../../src/features/participant/santa-thank-you'

const credentials = new URLSearchParams({ giver_id: 'p_001', pin: 'secret-pin' })

function provider(api, child) {
  return <ApiProvider.Provider value={api}>{child}</ApiProvider.Provider>
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

test('does not request thank-you content until both available and opened', () => {
  const api = { submit: vi.fn(), blob: vi.fn() }
  const view = render(
    provider(api, <SantaThankYou available={false} opened credentials={credentials} />),
  )

  expect(api.submit).not.toHaveBeenCalled()
  expect(api.blob).not.toHaveBeenCalled()

  view.rerender(provider(api, <SantaThankYou available opened={false} credentials={credentials} />))
  expect(api.submit).not.toHaveBeenCalled()
  expect(api.blob).not.toHaveBeenCalled()
})

test('loads thank-you note and photos with cloned credentials and revokes URLs on unmount', async () => {
  const firstBlob = new Blob(['first'], { type: 'image/png' })
  const secondBlob = new Blob(['second'], { type: 'image/png' })
  const createObjectURL = vi
    .fn()
    .mockReturnValueOnce('blob:first-thank-you')
    .mockReturnValueOnce('blob:second-thank-you')
  const revokeObjectURL = vi.fn()
  vi.stubGlobal('URL', { ...URL, createObjectURL, revokeObjectURL })
  const api = {
    submit: vi.fn().mockResolvedValue({
      recipient_name: 'johndoe',
      message: 'Loved the gift!',
      image_ids: ['image-1', 'image-2'],
    }),
    blob: vi.fn().mockResolvedValueOnce(firstBlob).mockResolvedValueOnce(secondBlob),
  }

  const view = render(provider(api, <SantaThankYou available opened credentials={credentials} />))

  expect(await screen.findByText('Loved the gift!')).toBeTruthy()
  expect(screen.getAllByRole('img')).toHaveLength(2)
  expect(api.submit).toHaveBeenCalledTimes(1)
  expect(api.submit.mock.calls[0][0]).toBe('/thank-you-view')
  expect(api.submit.mock.calls[0][1]).toBeInstanceOf(URLSearchParams)
  expect(api.submit.mock.calls[0][1]).not.toBe(credentials)
  expect(api.blob.mock.calls.map(([path]) => path)).toEqual([
    '/thank-you-image/image-1',
    '/thank-you-image/image-2',
  ])
  const blobCredentials = api.blob.mock.calls.map(([, body]) => body)
  expect(blobCredentials.every((body) => body instanceof URLSearchParams)).toBe(true)
  expect(blobCredentials[0]).not.toBe(blobCredentials[1])

  view.unmount()
  expect(revokeObjectURL).toHaveBeenCalledWith('blob:first-thank-you')
  expect(revokeObjectURL).toHaveBeenCalledWith('blob:second-thank-you')
})

test('surfaces an API error instead of rendering empty thank-you content', async () => {
  const api = {
    submit: vi.fn().mockRejectedValue(new ApiError('Thank-you unavailable.', 503)),
    blob: vi.fn(),
  }

  render(provider(api, <SantaThankYou available opened credentials={credentials} />))

  expect((await screen.findByRole('alert')).textContent).toBe('Thank-you unavailable.')
  expect(screen.queryByText('Loading thank-you...')).toBeNull()
  expect(api.blob).not.toHaveBeenCalled()
})

test('aborts a mid-flight thank-you view request on unmount', async () => {
  let rejectView
  const viewRequest = new Promise((resolve, reject) => {
    rejectView = reject
  })
  const api = { submit: vi.fn().mockReturnValue(viewRequest), blob: vi.fn() }
  const view = render(provider(api, <SantaThankYou available opened credentials={credentials} />))

  await vi.waitFor(() => expect(api.submit).toHaveBeenCalledTimes(1))
  const options = api.submit.mock.calls[0][2]
  expect(options?.signal).toBeInstanceOf(AbortSignal)

  view.unmount()
  expect(options.signal.aborted).toBe(true)
  rejectView(new Error('request aborted'))
  await Promise.resolve()
  expect(screen.queryByRole('alert')).toBeNull()
})

test('revokes created photo URLs when a later URL creation fails', async () => {
  const createObjectURL = vi
    .fn()
    .mockReturnValueOnce('blob:first-thank-you')
    .mockImplementationOnce(() => {
      throw new Error('URL creation failed')
    })
  const revokeObjectURL = vi.fn()
  vi.stubGlobal('URL', { ...URL, createObjectURL, revokeObjectURL })
  const api = {
    submit: vi.fn().mockResolvedValue({
      recipient_name: 'johndoe',
      message: 'Thank you!',
      image_ids: ['image-1', 'image-2'],
    }),
    blob: vi
      .fn()
      .mockResolvedValueOnce(new Blob(['first'], { type: 'image/jpeg' }))
      .mockResolvedValueOnce(new Blob(['second'], { type: 'image/jpeg' })),
  }

  render(provider(api, <SantaThankYou available opened credentials={credentials} />))

  expect(await screen.findByRole('alert')).toBeTruthy()
  expect(revokeObjectURL).toHaveBeenCalledTimes(1)
  expect(revokeObjectURL).toHaveBeenCalledWith('blob:first-thank-you')
})

test('aborts sibling image requests when one image read fails', async () => {
  const pendingImage = new Promise(() => {})
  const createObjectURL = vi.fn()
  const revokeObjectURL = vi.fn()
  vi.stubGlobal('URL', { ...URL, createObjectURL, revokeObjectURL })
  const api = {
    submit: vi.fn().mockResolvedValue({
      recipient_name: 'johndoe',
      message: 'Thank you!',
      image_ids: ['image-1', 'image-2'],
    }),
    blob: vi
      .fn()
      .mockRejectedValueOnce(new ApiError('Photo unavailable.', 503))
      .mockReturnValueOnce(pendingImage),
  }

  render(provider(api, <SantaThankYou available opened credentials={credentials} />))

  expect(await screen.findByRole('alert')).toBeTruthy()
  expect(api.blob).toHaveBeenCalledTimes(2)
  expect(api.blob.mock.calls.every(([, , options]) => options.signal.aborted)).toBe(true)
  expect(createObjectURL).not.toHaveBeenCalled()
  expect(revokeObjectURL).not.toHaveBeenCalled()
})

test('aborts a mid-flight image request on unmount without errors or leaked URLs', async () => {
  let rejectImage
  const imageRequest = new Promise((resolve, reject) => {
    rejectImage = reject
  })
  const createObjectURL = vi.fn()
  const revokeObjectURL = vi.fn()
  vi.stubGlobal('URL', { ...URL, createObjectURL, revokeObjectURL })
  const api = {
    submit: vi.fn().mockResolvedValue({
      recipient_name: 'johndoe',
      message: 'Thank you!',
      image_ids: ['image-1'],
    }),
    blob: vi.fn().mockReturnValue(imageRequest),
  }
  const view = render(provider(api, <SantaThankYou available opened credentials={credentials} />))

  await vi.waitFor(() => expect(api.blob).toHaveBeenCalledTimes(1))
  const { signal } = api.blob.mock.calls[0][2]
  view.unmount()
  expect(signal.aborted).toBe(true)

  rejectImage(new Error('request aborted'))
  await Promise.resolve()
  expect(createObjectURL).not.toHaveBeenCalled()
  expect(revokeObjectURL).not.toHaveBeenCalled()
  expect(screen.queryByRole('alert')).toBeNull()
})
