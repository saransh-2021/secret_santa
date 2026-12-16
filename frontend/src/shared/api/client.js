const TIMEOUT_MS = 60000
export class ApiError extends Error {
  status
  renewable
  constructor(message, status, renewable = false) {
    super(message)
    this.status = status
    this.renewable = renewable
  }
}
export function createClient(root = '', session) {
  async function send(path, body, binary = false) {
    try {
      const response = await fetch(`${root}${binary && !body ? '' : '/api'}${path}`, {
        method: body ? 'POST' : 'GET',
        body,
        mode: 'same-origin',
        credentials: 'same-origin',
        headers: { Accept: 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
        redirect: 'error',
        cache: 'no-store',
        signal: AbortSignal.timeout(TIMEOUT_MS),
      })
      const seconds = response.headers.get('X-Session-Seconds')
      if (seconds !== null) session?.(Number(seconds))
      if (!response.ok) {
        const data = response.headers.get('content-type')?.includes('application/json')
          ? await response.json()
          : {}
        throw new ApiError(
          typeof data.detail === 'string' ? data.detail : 'Request unavailable.',
          response.status,
          data.renewable === true,
        )
      }
      if (!binary) return await response.json()
      const filename = response.headers
        .get('content-disposition')
        ?.match(/filename="?([^";]+)/i)?.[1]
      if (!filename || !/^[\w.-]+\.(xlsx|zip)$/i.test(filename))
        throw new ApiError('Download unavailable.', response.status)
      const link = document.createElement('a')
      link.download = filename
      link.href = URL.createObjectURL(await response.blob())
      try {
        link.click()
      } finally {
        setTimeout(() => URL.revokeObjectURL(link.href), 1000)
      }
    } catch (error) {
      if (error instanceof ApiError) throw error
      throw new ApiError(
        body
          ? 'Result unknown. Check before trying again.'
          : 'Service unavailable. Please try again later.',
        0,
      )
    }
  }
  return {
    read: (path) => send(path),
    submit: (path, body) => send(path, body),
    download: (path, body) => send(path, body, true),
  }
}
