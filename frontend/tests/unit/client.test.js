// @vitest-environment jsdom
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { actions, exchangeStage, exchangeStageState, thankYouImagePath } from '../../src/app/router'
import { pages } from '../../src/features/organizer/routes'
import { ApiError, createClient } from '../../src/shared/api/client'

const ROOT = '/organizer-root'
const json = (body, init = {}) =>
  new Response(JSON.stringify(body), {
    status: 200,
    ...init,
    headers: { 'content-type': 'application/json', ...init.headers },
  })
const file = (name) =>
  new Response('bytes', { headers: { 'content-disposition': `attachment; filename="${name}"` } })
const calls = (mock) => mock.mock.calls.map(([url, init]) => [url, init.method])

let fetchMock
beforeEach(() => {
  fetchMock = vi.fn()
  vi.stubGlobal('fetch', fetchMock)
  URL.createObjectURL = vi.fn(() => 'blob:download')
  URL.revokeObjectURL = vi.fn()
})
afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

test('JSON reads and writes use the API prefix and report the session time', async () => {
  const session = vi.fn()
  fetchMock
    .mockResolvedValueOnce(json({ page: 1 }, { headers: { 'X-Session-Seconds': '90' } }))
    .mockResolvedValueOnce(json({ destination: '/done' }))
  const api = createClient(ROOT, session)
  const form = new FormData()
  expect(await api.read('/setup')).toEqual({ page: 1 })
  expect(await api.submit('/reset-status', form)).toEqual({ destination: '/done' })
  expect(calls(fetchMock)).toEqual([
    [`${ROOT}/api/setup`, 'GET'],
    [`${ROOT}/api/reset-status`, 'POST'],
  ])
  expect(fetchMock.mock.calls[1][1].body).toBe(form)
  expect(session).toHaveBeenCalledTimes(1)
  expect(session).toHaveBeenCalledWith(90)
})

test('the Email page uses the organizer API prefix', async () => {
  fetchMock.mockResolvedValueOnce(json({ deliveries: {} }))
  const api = createClient(ROOT)

  await api.read(pages.email)

  expect(calls(fetchMock)).toEqual([[`${ROOT}/api/email`, 'GET']])
})

test('server errors keep their detail, status and renewable flag', async () => {
  fetchMock
    .mockResolvedValueOnce(json({ detail: 'Link expired', renewable: true }, { status: 403 }))
    .mockResolvedValueOnce(new Response('<html>', { status: 502 }))
  const api = createClient()
  const expired = await api.submit('/dispatch-confirm', new FormData()).catch((error) => error)
  const gateway = await api.read('/').catch((error) => error)
  expect(expired).toBeInstanceOf(ApiError)
  expect([expired.message, expired.status, expired.renewable]).toEqual(['Link expired', 403, true])
  expect([gateway.message, gateway.status, gateway.renewable]).toEqual([
    'Request unavailable.',
    502,
    false,
  ])
})

test('network failures use different messages for reads and uncertain writes', async () => {
  fetchMock.mockRejectedValue(new TypeError('offline'))
  const api = createClient()
  const read = await api.read('/').catch((error) => error)
  const write = await api.submit('/reveal', new FormData()).catch((error) => error)
  expect([read.message, read.status]).toEqual(['Service unavailable. Please try again later.', 0])
  expect([write.message, write.status]).toEqual(['Result unknown. Check before trying again.', 0])
  expect(fetchMock).toHaveBeenCalledTimes(2)
})

test('workbook GETs skip the API prefix, ZIP POSTs use it, and files keep their names', async () => {
  vi.useFakeTimers()
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
  fetchMock
    .mockResolvedValueOnce(file('pairings_draw-1.xlsx'))
    .mockResolvedValueOnce(file('invites_draw-1.zip'))
  const api = createClient(ROOT)
  await api.download('/download-pairings.xlsx')
  await api.download('/email-action', new FormData())
  expect(calls(fetchMock)).toEqual([
    [`${ROOT}/download-pairings.xlsx`, 'GET'],
    [`${ROOT}/api/email-action`, 'POST'],
  ])
  expect(click.mock.contexts.map((link) => link.download)).toEqual([
    'pairings_draw-1.xlsx',
    'invites_draw-1.zip',
  ])
  expect(URL.revokeObjectURL).not.toHaveBeenCalled()
  vi.advanceTimersByTime(1000)
  expect(URL.revokeObjectURL).toHaveBeenCalledTimes(2)
})

test('a failed click still releases the URL and unsafe file names are refused', async () => {
  vi.useFakeTimers()
  const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {
    throw new Error('blocked')
  })
  fetchMock.mockResolvedValueOnce(file('pending.xlsx')).mockResolvedValueOnce(file('../run.exe'))
  const api = createClient(ROOT)
  const blocked = await api.download('/download-unrevealed.xlsx').catch((error) => error)
  const unsafe = await api.download('/download-unrevealed.xlsx').catch((error) => error)
  expect(blocked).toBeInstanceOf(ApiError)
  expect([unsafe.message, click.mock.calls.length]).toEqual(['Download unavailable.', 1])
  vi.advanceTimersByTime(1000)
  expect(URL.revokeObjectURL).toHaveBeenCalledTimes(1)
})

test('background and fresh reads bypass warm data without reusing foreground inflight reads', async () => {
  let releaseForeground
  fetchMock.mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        releaseForeground = resolve
      }),
  )
  fetchMock.mockImplementation(() => Promise.resolve(json({ page: 2 })))
  const api = createClient(ROOT)

  const foreground = api.read('/setup')
  await api.read('/setup', { background: true })
  expect(fetchMock).toHaveBeenCalledTimes(2)
  expect(fetchMock.mock.calls[1][1].headers['X-Organizer-Sync']).toBe('background')
  releaseForeground(json({ page: 1 }))
  await foreground

  api.prime('/actions')
  await Promise.resolve()
  await api.read('/actions', { background: true })
  await api.read('/actions', { fresh: true })
  await api.read('/actions')
  expect(fetchMock).toHaveBeenCalledTimes(6)
  expect(fetchMock.mock.calls[3][1].headers['X-Organizer-Sync']).toBe('background')
  expect(fetchMock.mock.calls[4][1].headers).not.toHaveProperty('X-Organizer-Sync')
})

test('primed reads expire at 2500 ms and are consumed once', async () => {
  fetchMock.mockImplementation(() => Promise.resolve(json({ page: 1 })))
  const now = vi.spyOn(Date, 'now').mockReturnValue(0)
  const api = createClient()

  api.prime('/fresh-prime')
  now.mockReturnValue(2499)
  await expect(api.read('/fresh-prime')).resolves.toEqual({ page: 1 })
  expect(fetchMock).toHaveBeenCalledTimes(1)
  await api.read('/fresh-prime')
  expect(fetchMock).toHaveBeenCalledTimes(2)

  now.mockReturnValue(0)
  api.prime('/expired-prime')
  await new Promise((resolve) => setTimeout(resolve, 0))
  now.mockReturnValue(2500)
  await api.read('/expired-prime')
  expect(fetchMock).toHaveBeenCalledTimes(4)
})

test('pending reads are shared, primed reads are used once and failed reads can be retried', async () => {
  fetchMock.mockImplementation(() => Promise.resolve(json({ page: 1 })))
  const now = vi.spyOn(Date, 'now').mockReturnValue(0)
  const api = createClient()
  await Promise.all([api.read('/'), api.read('/')])
  expect(fetchMock).toHaveBeenCalledTimes(1)
  api.prime('/register')
  api.prime('/register')
  await api.read('/register')
  expect(fetchMock).toHaveBeenCalledTimes(2)
  await api.read('/register')
  expect(fetchMock).toHaveBeenCalledTimes(3)
  api.prime('/forgot-pin')
  await new Promise((resolve) => setTimeout(resolve, 0))
  now.mockReturnValue(2501)
  await api.read('/forgot-pin')
  expect(fetchMock).toHaveBeenCalledTimes(5)
  fetchMock.mockImplementationOnce(() => Promise.reject(new TypeError('offline')))
  await expect(api.read('/resend-dispatch')).rejects.toBeInstanceOf(ApiError)
  await expect(api.read('/resend-dispatch')).resolves.toEqual({ page: 1 })
  expect(fetchMock).toHaveBeenCalledTimes(7)
})

test('prime cache evicts the oldest path after eight entries', async () => {
  fetchMock.mockImplementation(() => Promise.resolve(json({ page: 1 })))
  vi.spyOn(Date, 'now').mockReturnValue(0)
  const api = createClient()

  for (let index = 0; index < 9; index += 1) api.prime(`/prime-${index}`)
  expect(fetchMock).toHaveBeenCalledTimes(9)
  await new Promise((resolve) => setTimeout(resolve, 0))

  await api.read('/prime-0')
  expect(fetchMock).toHaveBeenCalledTimes(10)
  await api.read('/prime-8')
  expect(fetchMock).toHaveBeenCalledTimes(10)
})

test('a failed prime is rejected once and remains retryable afterward', async () => {
  fetchMock.mockRejectedValueOnce(new TypeError('offline')).mockResolvedValueOnce(json({ page: 2 }))
  vi.spyOn(Date, 'now').mockReturnValue(0)
  const api = createClient()

  api.prime('/failed-prime')
  await new Promise((resolve) => setTimeout(resolve, 0))
  const failed = await api.read('/failed-prime').catch((error) => error)

  expect(failed).toBeInstanceOf(ApiError)
  expect([failed.message, failed.status]).toEqual([
    'Service unavailable. Please try again later.',
    0,
  ])
  await expect(api.read('/failed-prime')).resolves.toEqual({ page: 2 })
  expect(fetchMock).toHaveBeenCalledTimes(2)
})

test('malformed JSON falls through to the unreachable read error', async () => {
  fetchMock.mockResolvedValueOnce(
    new Response('{not-json', { headers: { 'content-type': 'application/json' } }),
  )
  const api = createClient()

  const failure = await api.read('/broken-json').catch((error) => error)

  expect(failure).toBeInstanceOf(ApiError)
  expect([failure.message, failure.status]).toEqual([
    'Service unavailable. Please try again later.',
    0,
  ])
})

test('participant submits preserve caller cancellation', async () => {
  const controller = new AbortController()
  let combinedSignal
  fetchMock.mockImplementationOnce((_url, init) => {
    combinedSignal = init.signal
    controller.abort()
    return Promise.reject(combinedSignal.reason)
  })
  const api = createClient()

  const abortError = await api
    .submit('/thank-you-view', new URLSearchParams({ pin: 'secret-pin' }), {
      signal: controller.signal,
    })
    .catch((error) => error)

  expect(combinedSignal).toBeInstanceOf(AbortSignal)
  expect(combinedSignal.aborted).toBe(true)
  expect(abortError).toBe(controller.signal.reason)
  expect(abortError.name).toBe('AbortError')
})

test('thank-you JPEG blobs POST under API and update the session without downloads', async () => {
  const session = vi.fn()
  const credentials = new FormData()
  credentials.set('token', 'opaque-token')
  const createElement = vi.spyOn(document, 'createElement')
  fetchMock.mockResolvedValueOnce(
    new Response(Uint8Array.from([0xff, 0xd8, 0xff, 0xd9]), {
      status: 200,
      headers: {
        'content-type': 'image/jpeg',
        'X-Session-Seconds': '75',
      },
    }),
  )
  const api = createClient(ROOT, session)

  const image = await api.blob('/thank-you-image/opaque123', credentials)

  expect(fetchMock).toHaveBeenCalledTimes(1)
  expect(fetchMock.mock.calls[0][0]).toBe(`${ROOT}/api/thank-you-image/opaque123`)
  expect(fetchMock.mock.calls[0][1].method).toBe('POST')
  expect(fetchMock.mock.calls[0][1].body).toBe(credentials)
  expect(fetchMock.mock.calls[0][1].headers['X-Requested-With']).toBe('XMLHttpRequest')
  expect(session).toHaveBeenCalledWith(75)
  expect(Object.prototype.toString.call(image)).toBe('[object Blob]')
  expect(image.type).toBe('image/jpeg')
  expect(createElement.mock.calls.filter(([tag]) => tag === 'a')).toHaveLength(0)
})

test('thank-you blobs map JSON 404 and 503 responses to exact ApiErrors', async () => {
  fetchMock
    .mockResolvedValueOnce(json({ detail: 'Thank-you image not found.' }, { status: 404 }))
    .mockResolvedValueOnce(json({ detail: 'Image storage unavailable.' }, { status: 503 }))
  const api = createClient()

  const missing = await api.blob('/thank-you-image/missing').catch((error) => error)
  const unavailable = await api.blob('/thank-you-image/unavailable').catch((error) => error)

  expect(missing).toBeInstanceOf(ApiError)
  expect([missing.status, missing.message]).toEqual([404, 'Thank-you image not found.'])
  expect(unavailable).toBeInstanceOf(ApiError)
  expect([unavailable.status, unavailable.message]).toEqual([503, 'Image storage unavailable.'])
})

test('thank-you blobs forward caller abort signals and preserve caller cancellation', async () => {
  const controller = new AbortController()
  let combinedSignal
  fetchMock.mockImplementationOnce((_url, init) => {
    combinedSignal = init.signal
    controller.abort()
    return Promise.reject(combinedSignal.reason)
  })
  const api = createClient()

  const abortError = await api
    .blob('/thank-you-image/opaque123', undefined, { signal: controller.signal })
    .catch((error) => error)

  expect(combinedSignal).toBeInstanceOf(AbortSignal)
  expect(combinedSignal.aborted).toBe(true)
  expect(combinedSignal.reason).toBe(controller.signal.reason)
  expect(abortError).toBe(controller.signal.reason)
  expect(abortError.name).toBe('AbortError')
})

test('thank-you router helpers and exchange stages match the expected values', () => {
  expect(actions.thankYouView).toBe('/thank-you-view')
  expect(thankYouImagePath('opaque/id ?')).toBe('/thank-you-image/opaque%2Fid%20%3F')
  expect(exchangeStage).toEqual({
    registration: 'registration',
    matching: 'matching',
    dispatch: 'dispatch',
    delivery: 'delivery',
    revealDay: 'reveal_day',
  })
  expect(exchangeStageState).toEqual({
    completed: 'completed',
    current: 'current',
    upcoming: 'upcoming',
  })
})
