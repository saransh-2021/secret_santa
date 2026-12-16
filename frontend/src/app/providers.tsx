import { createContext, useContext, useRef, useState } from 'react'
import { ApiError, type Api } from '../shared/api/client'

export const ApiProvider = createContext<Api | null>(null)
export function useApi() {
  const api = useContext(ApiProvider)
  if (!api) throw new Error('Missing API provider')
  return api
}

export function useTask() {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<ApiError>()
  const active = useRef(false)
  async function run(operation: () => Promise<void>) {
    if (active.current) return
    active.current = true
    setBusy(true)
    setError(undefined)
    try {
      await operation()
    } catch (reason) {
      if (!(reason instanceof ApiError)) throw reason
      setError(reason)
    } finally {
      active.current = false
      setBusy(false)
    }
  }
  return { busy, error, run }
}
