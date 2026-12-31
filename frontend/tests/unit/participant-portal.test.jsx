// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { ApiProvider } from '../../src/app/providers'
import { actions, routes } from '../../src/app/router'
import { Participant } from '../../src/features/participant/portal'
import { ApiError } from '../../src/shared/api/client'

vi.mock('../../src/features/participant/guess-game', () => ({
  GuessGame: (props) => (
    <div data-testid="guess-game" data-self-id={props.selfId}>
      {props.game.is_open ? 'Game open' : 'Game closed'}
      <button onClick={() => props.onGuess('p_002')}>Guess in game</button>
      <button onClick={() => props.onHint('A useful hint')}>Hint in game</button>
    </div>
  ),
}))

const request = { arrival_date_label: 'Dec 24' }
const closedGame = {
  is_open: false,
  shown_santa: null,
  player: null,
  santa: null,
  board: null,
}
const openGame = { ...closedGame, is_open: true, board: [] }

function provider(submit, child) {
  return <ApiProvider.Provider value={{ submit }}>{child}</ApiProvider.Provider>
}

function revealForm() {
  fireEvent.change(screen.getByRole('combobox', { name: 'Your name' }), {
    target: { value: 'p_001' },
  })
  fireEvent.change(screen.getByLabelText('Private PIN'), { target: { value: 'secret-pin' } })
  fireEvent.click(screen.getByRole('button', { name: 'Reveal my match' }))
}

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

test('reveal submits URLSearchParams credentials and maps check-in updates to match status', async () => {
  const match = {
    event: {},
    recipient: { name: 'Recipient', address: 'Delivery address' },
    receipt_visible: true,
    receipt_request: request,
    received: null,
    dispatch_visible: false,
    dispatch_request: request,
    dispatched: null,
    reveal_count: 1,
    draw_id: 'draw-1',
    commitment_prefix: 'commitment',
  }
  const submit = vi
    .fn()
    .mockResolvedValueOnce({ token: 'game-token', game: closedGame })
    .mockResolvedValueOnce(match)
    .mockResolvedValueOnce({ message: 'Saved.', purposes: [] })
  render(
    provider(
      submit,
      <Participant
        page={{ draw_ready: true, participants: [{ giver_id: 'p_001', name: 'Test Member' }] }}
        navigate={vi.fn()}
      />,
    ),
  )

  revealForm()
  await screen.findByRole('heading', { name: 'Gift receipt check-in' })
  expect(screen.queryByRole('heading', { name: 'Gift dispatch check-in' })).toBeNull()
  expect(submit.mock.calls[0][0]).toBe(actions.guessGameJoin)
  expect(submit.mock.calls[1][0]).toBe(actions.reveal)
  expect(submit.mock.calls[1][1]).toBeInstanceOf(URLSearchParams)
  expect(Object.fromEntries(submit.mock.calls[1][1].entries())).toEqual({
    giver_id: 'p_001',
    pin: 'secret-pin',
  })

  fireEvent.click(screen.getByRole('button', { name: 'Not yet' }))
  await screen.findByText('Not yet', { exact: true })
  const checkInForm = submit.mock.calls[2][1]
  expect(submit.mock.calls[2][0]).toBe(routes.checkInEmail)
  expect(Object.fromEntries(checkInForm.entries())).toEqual({
    giver_id: 'p_001',
    pin: 'secret-pin',
    check_in_purpose: 'receipt',
    answer: 'no',
    confirm: '1',
  })
  expect(screen.getByRole('heading', { name: 'Gift receipt check-in' })).toBeTruthy()
})

test('failed reveal can retry and hiding resets the revealed match and credentials', async () => {
  const match = {
    event: {},
    recipient: { name: 'Recipient', address: 'Delivery address' },
    receipt_visible: true,
    receipt_request: null,
    received: null,
    dispatch_visible: true,
    dispatch_request: null,
    dispatched: null,
    reveal_count: 1,
    draw_id: 'draw-1',
    commitment_prefix: 'commitment',
  }
  const submit = vi
    .fn()
    .mockResolvedValueOnce({ token: 'first-token', game: closedGame })
    .mockRejectedValueOnce(new ApiError('Private PIN did not match.', 403))
    .mockResolvedValueOnce({ token: 'second-token', game: closedGame })
    .mockResolvedValueOnce(match)
  render(
    provider(
      submit,
      <Participant
        page={{ draw_ready: true, participants: [{ giver_id: 'p_001', name: 'Test Member' }] }}
        navigate={vi.fn()}
      />,
    ),
  )

  revealForm()
  await screen.findByRole('alert')
  expect(screen.getByRole('alert').textContent).toBe('Private PIN did not match.')
  fireEvent.change(screen.getByLabelText('Private PIN'), { target: { value: 'new-pin' } })
  fireEvent.click(screen.getByRole('button', { name: 'Reveal my match' }))

  await screen.findByRole('button', { name: 'Hide match' })
  expect(screen.queryByRole('alert')).toBeNull()
  expect(submit.mock.calls[3][1].get('pin')).toBe('new-pin')
  fireEvent.click(screen.getByRole('button', { name: 'Hide match' }))

  await waitFor(() => expect(screen.getByRole('combobox', { name: 'Your name' }).value).toBe(''))
  expect(screen.getByLabelText('Private PIN').value).toBe('')
})

test('an open game renders without revealing the match', async () => {
  const submit = vi.fn().mockResolvedValueOnce({ token: 'game-token', game: openGame })
  render(
    provider(
      submit,
      <Participant
        page={{
          draw_ready: true,
          participants: [
            { giver_id: 'p_001', name: 'johndoe' },
            { giver_id: 'p_002', name: 'janedoe' },
          ],
        }}
        navigate={vi.fn()}
      />,
    ),
  )

  revealForm()
  await screen.findByTestId('guess-game')

  expect(screen.getByTestId('guess-game').dataset.selfId).toBe('p_001')
  expect(submit).toHaveBeenCalledTimes(1)
  expect(submit.mock.calls[0][0]).toBe(actions.guessGameJoin)
})

test('a join 401 does not reveal, while another join failure falls back to reveal', async () => {
  const denied = vi.fn().mockRejectedValueOnce(new ApiError('Invalid selection or PIN.', 401))
  const deniedView = render(
    provider(
      denied,
      <Participant
        page={{ draw_ready: true, participants: [{ giver_id: 'p_001', name: 'johndoe' }] }}
        navigate={vi.fn()}
      />,
    ),
  )
  revealForm()
  await screen.findByRole('alert')
  expect(screen.getByRole('alert').textContent).toBe('Invalid selection or PIN.')
  expect(denied).toHaveBeenCalledTimes(1)
  deniedView.unmount()

  const match = {
    event: {},
    recipient: { name: 'Recipient' },
    receipt_visible: false,
    receipt_request: null,
    dispatch_visible: false,
    dispatch_request: null,
    reveal_count: 1,
    draw_id: 'draw-1',
    commitment_prefix: 'commitment',
  }
  const fallback = vi
    .fn()
    .mockRejectedValueOnce(new ApiError('Game storage unavailable.', 503))
    .mockResolvedValueOnce(match)
  render(
    provider(
      fallback,
      <Participant
        page={{ draw_ready: true, participants: [{ giver_id: 'p_001', name: 'johndoe' }] }}
        navigate={vi.fn()}
      />,
    ),
  )
  revealForm()
  await screen.findByRole('button', { name: 'Hide match' })

  expect(fallback.mock.calls[1][0]).toBe(actions.reveal)
  expect(screen.getByRole('alert').textContent).toMatch(/guessing game is unavailable/i)
})

test('a closed polled game offers reveal with the retained in-memory credentials', async () => {
  vi.useFakeTimers()
  const match = {
    event: {},
    recipient: { name: 'Recipient' },
    receipt_visible: false,
    receipt_request: null,
    dispatch_visible: false,
    dispatch_request: null,
    reveal_count: 1,
    draw_id: 'draw-1',
    commitment_prefix: 'commitment',
  }
  const submit = vi
    .fn()
    .mockResolvedValueOnce({ token: 'game-token', game: openGame })
    .mockResolvedValueOnce(closedGame)
    .mockResolvedValueOnce(match)
  render(
    provider(
      submit,
      <Participant
        page={{ draw_ready: true, participants: [{ giver_id: 'p_001', name: 'johndoe' }] }}
        navigate={vi.fn()}
      />,
    ),
  )

  await act(async () => revealForm())
  expect(screen.getByTestId('guess-game')).toBeTruthy()
  await act(async () => vi.advanceTimersByTimeAsync(4_000))
  expect(screen.getByRole('button', { name: 'Reveal my match' })).toBeTruthy()
  await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Reveal my match' })))
  expect(screen.getByRole('button', { name: 'Hide match' })).toBeTruthy()

  expect(submit.mock.calls[2][0]).toBe(actions.reveal)
  expect(submit.mock.calls[2][1].get('pin')).toBe('secret-pin')
})
