// @vitest-environment jsdom
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import { ApiProvider } from '../../src/app/providers'
import { actions } from '../../src/app/router'
import { useGuessGame } from '../../src/features/participant/use-guess-game'
import { ApiError } from '../../src/shared/api/client'

const openGame = {
  is_open: true,
  shown_santa: null,
  player: null,
  santa: null,
  board: [],
}

function wrapper(submit) {
  return function Provider({ children }) {
    return <ApiProvider.Provider value={{ submit }}>{children}</ApiProvider.Provider>
  }
}

beforeEach(() => {
  vi.useFakeTimers()
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.restoreAllMocks()
  Object.defineProperty(document, 'hidden', { configurable: true, value: false })
})

test('joins with form-encoded credentials and owns the in-memory session', async () => {
  const submit = vi.fn().mockResolvedValueOnce({ token: 'game-token', game: openGame })
  const { result } = renderHook(() => useGuessGame(), { wrapper: wrapper(submit) })

  await act(() => result.current.join('p_001', 'secret-pin'))

  expect(submit).toHaveBeenCalledWith(actions.guessGameJoin, expect.any(URLSearchParams))
  expect(Object.fromEntries(submit.mock.calls[0][1].entries())).toEqual({
    giver_id: 'p_001',
    pin: 'secret-pin',
  })
  expect(result.current.token).toBe('game-token')
  expect(result.current.game).toBe(openGame)
  expect(result.current.selfId).toBe('p_001')
  expect(result.current.credentials.get('pin')).toBe('secret-pin')
})

test('polls every four seconds without overlap and pauses while hidden', async () => {
  let finishPoll
  const pendingPoll = new Promise((resolve) => {
    finishPoll = resolve
  })
  const submit = vi
    .fn()
    .mockResolvedValueOnce({ token: 'game-token', game: openGame })
    .mockReturnValueOnce(pendingPoll)
  const { result } = renderHook(() => useGuessGame(), { wrapper: wrapper(submit) })
  await act(() => result.current.join('p_001', 'secret-pin'))

  await act(() => vi.advanceTimersByTimeAsync(3_999))
  expect(submit).toHaveBeenCalledTimes(1)
  await act(() => vi.advanceTimersByTimeAsync(1))
  expect(submit).toHaveBeenCalledTimes(2)
  expect(submit.mock.calls[1][0]).toBe(actions.guessGameState)
  expect(submit.mock.calls[1][1].get('token')).toBe('game-token')

  await act(() => vi.advanceTimersByTimeAsync(8_000))
  expect(submit).toHaveBeenCalledTimes(2)
  await act(async () => finishPoll(openGame))

  Object.defineProperty(document, 'hidden', { configurable: true, value: true })
  document.dispatchEvent(new Event('visibilitychange'))
  await act(() => vi.advanceTimersByTimeAsync(8_000))
  expect(submit).toHaveBeenCalledTimes(2)
})

test('a polling 401 forgets the participant session and reports the expiry', async () => {
  const submit = vi
    .fn()
    .mockResolvedValueOnce({ token: 'game-token', game: openGame })
    .mockRejectedValueOnce(new ApiError('Session expired.', 401))
  const { result } = renderHook(() => useGuessGame(), { wrapper: wrapper(submit) })
  await act(() => result.current.join('p_001', 'secret-pin'))

  await act(() => vi.advanceTimersByTimeAsync(4_000))

  expect(result.current.token).toBeUndefined()
  expect(result.current.game).toBeUndefined()
  expect(result.current.credentials).toBeUndefined()
  expect(result.current.error?.message).toBe('Session expired.')
})

test('polling failures keep the last view and action submissions return success', async () => {
  const updated = { ...openGame, board: [{ name: 'johndoe' }] }
  const submit = vi
    .fn()
    .mockResolvedValueOnce({ token: 'game-token', game: openGame })
    .mockRejectedValueOnce(new ApiError('Service unavailable.', 503))
    .mockResolvedValueOnce(updated)
    .mockRejectedValueOnce(new ApiError('That guess is not allowed.', 409))
  const { result } = renderHook(() => useGuessGame(), { wrapper: wrapper(submit) })
  await act(() => result.current.join('p_001', 'secret-pin'))

  await act(() => vi.advanceTimersByTimeAsync(4_000))
  expect(result.current.game).toBe(openGame)
  expect(result.current.error?.message).toBe('Service unavailable.')

  await act(async () => {
    expect(await result.current.guess('p_002')).toBe(true)
  })
  expect(result.current.game).toBe(updated)
  expect(submit.mock.calls[2][0]).toBe(actions.guessGameGuess)
  expect(Object.fromEntries(submit.mock.calls[2][1].entries())).toEqual({
    token: 'game-token',
    guessed_giver_id: 'p_002',
  })

  await act(async () => {
    expect(await result.current.hint('Look for the green scarf.')).toBe(false)
  })
  expect(result.current.error?.message).toBe('That guess is not allowed.')
  expect(submit.mock.calls[3][0]).toBe(actions.guessGameHint)
})

test('logout clears the token, game, credentials, and future polling', async () => {
  const submit = vi.fn().mockResolvedValueOnce({ token: 'game-token', game: openGame })
  const { result } = renderHook(() => useGuessGame(), { wrapper: wrapper(submit) })
  await act(() => result.current.join('p_001', 'secret-pin'))

  act(() => result.current.logout())
  await act(() => vi.advanceTimersByTimeAsync(8_000))

  expect(result.current.token).toBeUndefined()
  expect(result.current.game).toBeUndefined()
  expect(result.current.credentials).toBeUndefined()
  expect(submit).toHaveBeenCalledTimes(1)
})
