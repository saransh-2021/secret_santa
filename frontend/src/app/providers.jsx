import { createContext, useCallback, useContext, useRef, useState } from 'react'
import { ApiError } from '../shared/api/client'
export const ApiProvider = createContext(null)
export function useApi() {
  const api = useContext(ApiProvider)
  if (!api) throw new Error('Missing API provider')
  return api
}
export function useTask() {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState()
  const active = useRef(false)
  const clearError = useCallback(() => setError(undefined), [])
  const run = useCallback(async (operation) => {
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
  }, [])
  return { busy, error, clearError, run }
}
