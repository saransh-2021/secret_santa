const TIMEOUT_MS = 60000
export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly renewable = false,
  ) {
    super(message)
  }
}

export type Fields = FormData | URLSearchParams
export interface Api {
  read<Result>(path: string): Promise<Result>
  submit<Result>(path: string, form: Fields): Promise<Result>
}

export function createClient(root = ''): Api {
  async function request<Result>(path: string, body?: Fields): Promise<Result> {
    try {
      const response = await fetch(`${root}/api${path}`, {
        method: body ? 'POST' : 'GET',
        body,
        mode: 'same-origin',
        credentials: 'same-origin',
        headers: { Accept: 'application/json', 'X-Requested-With': 'XMLHttpRequest' },
        redirect: 'error',
        cache: 'no-store',
        signal: AbortSignal.timeout(TIMEOUT_MS),
      })
      const data = await response.json()
      if (!response.ok)
        throw new ApiError(
          typeof data.detail === 'string' ? data.detail : 'Request unavailable.',
          response.status,
          data.renewable === true,
        )
      return data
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
  return { read: request, submit: request }
}
