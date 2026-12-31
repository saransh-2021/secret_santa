import { useCallback, useEffect, useRef, useState } from 'react'
import { useApi } from '../../app/providers'
import { actions } from '../../app/router'
import { ApiError, UNAUTHORIZED } from '../../shared/api/client'

export { guessGameTurnStatus } from '../../app/router'

const POLL_INTERVAL_MS = 4000

function tokenForm(token) {
  return new URLSearchParams({ token })
}

export function useGuessGame() {
  const api = useApi()
  const [token, setToken] = useState()
  const [game, setGame] = useState()
  const [credentials, setCredentials] = useState()
  const [selfId, setSelfId] = useState()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState()
  const tokenRef = useRef()
  const actionRef = useRef(false)
  const pollRef = useRef()

  const forgetSession = useCallback((reason) => {
    tokenRef.current = undefined
    setToken(undefined)
    setGame(undefined)
    setCredentials(undefined)
    setSelfId(undefined)
    setError(reason)
  }, [])

  const logout = useCallback(() => {
    forgetSession(undefined)
  }, [forgetSession])

  const join = useCallback(
    async (giverId, pin) => {
      if (actionRef.current) return false
      actionRef.current = true
      setBusy(true)
      setError(undefined)
      const nextCredentials = new URLSearchParams({
        giver_id: String(giverId),
        pin: String(pin),
      })
      try {
        const response = await api.submit(actions.guessGameJoin, nextCredentials)
        tokenRef.current = response.token
        setToken(response.token)
        setGame(response.game)
        setCredentials(nextCredentials)
        setSelfId(String(giverId))
        return response.game
      } catch (reason) {
        if (!(reason instanceof ApiError)) throw reason
        setError(reason)
        throw reason
      } finally {
        actionRef.current = false
        setBusy(false)
      }
    },
    [api],
  )

  const submit = useCallback(
    async (path, body) => {
      if (!tokenRef.current || actionRef.current) return false
      if (pollRef.current) await pollRef.current
      if (!tokenRef.current) return false
      actionRef.current = true
      setBusy(true)
      setError(undefined)
      const activeToken = tokenRef.current
      try {
        const nextGame = await api.submit(path, body(activeToken))
        if (tokenRef.current === activeToken) setGame(nextGame)
        return true
      } catch (reason) {
        if (!(reason instanceof ApiError)) throw reason
        if (reason.status === UNAUTHORIZED) forgetSession(reason)
        else setError(reason)
        return false
      } finally {
        actionRef.current = false
        setBusy(false)
      }
    },
    [api, forgetSession],
  )

  const guess = useCallback(
    (guessedGiverId) =>
      submit(actions.guessGameGuess, (activeToken) => {
        const body = tokenForm(activeToken)
        body.set('guessed_giver_id', String(guessedGiverId))
        return body
      }),
    [submit],
  )

  const hint = useCallback(
    (text) =>
      submit(actions.guessGameHint, (activeToken) => {
        const body = tokenForm(activeToken)
        body.set('text', String(text))
        return body
      }),
    [submit],
  )

  useEffect(() => {
    if (!token) return undefined
    let current = true
    let timer

    function schedule() {
      clearTimeout(timer)
      if (!current || document.hidden || tokenRef.current !== token) return
      timer = setTimeout(poll, POLL_INTERVAL_MS)
    }

    async function poll() {
      timer = undefined
      if (!current || document.hidden || tokenRef.current !== token) return
      if (actionRef.current || pollRef.current) {
        schedule()
        return
      }
      const request = api
        .submit(actions.guessGameState, tokenForm(token))
        .then((nextGame) => {
          if (current && tokenRef.current === token) {
            setGame(nextGame)
            setError(undefined)
          }
        })
        .catch((reason) => {
          if (!(reason instanceof ApiError)) throw reason
          if (!current || tokenRef.current !== token) return
          if (reason.status === UNAUTHORIZED) forgetSession(reason)
          else setError(reason)
        })
        .finally(() => {
          if (pollRef.current === request) pollRef.current = undefined
          schedule()
        })
      pollRef.current = request
      await request
    }

    function handleVisibilityChange() {
      clearTimeout(timer)
      if (!document.hidden) schedule()
    }

    document.addEventListener('visibilitychange', handleVisibilityChange)
    schedule()
    return () => {
      current = false
      clearTimeout(timer)
      document.removeEventListener('visibilitychange', handleVisibilityChange)
    }
  }, [api, forgetSession, token])

  return {
    busy,
    credentials,
    error,
    game,
    guess,
    hint,
    join,
    logout,
    selfId,
    token,
  }
}
