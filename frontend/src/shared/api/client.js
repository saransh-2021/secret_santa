const TIMEOUT_MS = 60000
const MAX_PRIMED_PATHS = 8
const PRIME_TTL_MS = 2500
const URL_RELEASE_MS = 1000
const DOWNLOAD_NAME = /^[\w.-]+\.(xlsx|zip)$/i
export const API_PREFIX = '/api'
export const UNAUTHORIZED = 401
export class ApiError extends Error {
  status
  renewable
  constructor(message, status, renewable = false) {
    super(message)
    this.status = status
    this.renewable = renewable
  }
}
// Workbook GETs are served next to the API; every other request goes through it.
function endpoint(root, path, body, binary) {
  return `${root}${binary && !body ? '' : API_PREFIX}${path}`
}
async function readError(response) {
  const data = response.headers.get('content-type')?.includes('application/json')
    ? await response.json()
    : {}
  return new ApiError(
    typeof data.detail === 'string' ? data.detail : 'Request unavailable.',
    response.status,
    data.renewable === true,
  )
}
function updateSession(response, session) {
  const seconds = response.headers.get('X-Session-Seconds')
  if (seconds !== null) session?.(Number(seconds))
}
async function saveDownload(response) {
  const filename = response.headers.get('content-disposition')?.match(/filename="?([^";]+)/i)?.[1]
  if (!filename || !DOWNLOAD_NAME.test(filename))
    throw new ApiError('Download unavailable.', response.status)
  const link = document.createElement('a')
  link.download = filename
  link.href = URL.createObjectURL(await response.blob())
  try {
    link.click()
  } finally {
    setTimeout(() => URL.revokeObjectURL(link.href), URL_RELEASE_MS)
  }
}
function unreachable(body) {
  return new ApiError(
    body
      ? 'Result unknown. Check before trying again.'
      : 'Service unavailable. Please try again later.',
    0,
  )
}
export function createClient(root = '', session) {
  const inflight = new Map()
  const primed = new Map()
  async function send(path, body, binary = false, extraHeaders = {}, options) {
    const timeoutSignal = AbortSignal.timeout(TIMEOUT_MS)
    const signal = options?.signal
      ? AbortSignal.any([options.signal, timeoutSignal])
      : timeoutSignal
    try {
      const response = await fetch(endpoint(root, path, body, binary), {
        method: body ? 'POST' : 'GET',
        body,
        mode: 'same-origin',
        credentials: 'same-origin',
        headers: {
          Accept: 'application/json',
          'X-Requested-With': 'XMLHttpRequest',
          ...extraHeaders,
        },
        redirect: 'error',
        cache: 'no-store',
        signal,
      })
      updateSession(response, session)
      if (!response.ok) throw await readError(response)
      return binary ? await saveDownload(response) : await response.json()
    } catch (error) {
      if (options?.signal?.aborted === true) throw error
      if (error instanceof ApiError) throw error
      throw unreachable(body)
    }
  }
  function fetchOnce(path, mode = 'foreground') {
    const key = `${mode}:${path}`
    const existing = inflight.get(key)
    if (existing) return existing
    const request = send(
      path,
      undefined,
      false,
      mode === 'background' ? { 'X-Organizer-Sync': 'background' } : {},
    ).finally(() => inflight.delete(key))
    inflight.set(key, request)
    return request
  }
  function read(path, { background = false, fresh = false } = {}) {
    if (background || fresh) primed.delete(path)
    else {
      const warm = primed.get(path)
      if (warm) {
        primed.delete(path)
        if (warm.expires > Date.now()) return warm.promise
      }
    }
    return fetchOnce(path, background ? 'background' : fresh ? 'fresh' : 'foreground')
  }
  function prime(path) {
    const warm = primed.get(path)
    if ((warm && warm.expires > Date.now()) || inflight.has(`foreground:${path}`)) return
    if (primed.size >= MAX_PRIMED_PATHS) primed.delete(primed.keys().next().value)
    const promise = fetchOnce(path)
    promise.catch(() => {})
    primed.set(path, { promise, expires: Date.now() + PRIME_TTL_MS })
  }
  async function blob(path, body, options) {
    const signal = options?.signal
      ? AbortSignal.any([options.signal, AbortSignal.timeout(TIMEOUT_MS)])
      : AbortSignal.timeout(TIMEOUT_MS)
    try {
      const response = await fetch(`${root}${API_PREFIX}${path}`, {
        method: body ? 'POST' : 'GET',
        body,
        mode: 'same-origin',
        credentials: 'same-origin',
        headers: {
          Accept: 'image/*, application/json',
          'X-Requested-With': 'XMLHttpRequest',
        },
        redirect: 'error',
        cache: 'no-store',
        signal,
      })
      updateSession(response, session)
      if (!response.ok) throw await readError(response)
      return await response.blob()
    } catch (error) {
      if (options?.signal?.aborted === true) throw error
      if (error instanceof ApiError) throw error
      throw unreachable(body)
    }
  }
  return {
    read,
    prime,
    submit: (path, body, options) => send(path, body, false, {}, options),
    download: (path, body) => send(path, body, true),
    blob,
  }
}
