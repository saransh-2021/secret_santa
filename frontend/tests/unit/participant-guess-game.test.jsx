// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { GuessGame } from '../../src/features/participant/guess-game'

const participants = [
  { giver_id: 'p_001', name: 'johndoe' },
  { giver_id: 'p_002', name: 'janedoe' },
  { giver_id: 'p_003', name: 'alexdoe' },
  { giver_id: 'p_004', name: 'samdoe' },
]

function player(status = 'active') {
  return {
    status,
    chances_left: 2,
    guesses: [{ name: 'janedoe', correct: false }],
    hints: ['I like practical gifts.'],
  }
}

function renderGame(game, props = {}) {
  return render(
    <GuessGame
      game={game}
      participants={participants}
      selfId="p_001"
      onGuess={vi.fn().mockResolvedValue(true)}
      onHint={vi.fn().mockResolvedValue(true)}
      busy={false}
      error={null}
      {...props}
    />,
  )
}

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

test('player can choose only eligible participants and submit a guess', async () => {
  const onGuess = vi.fn().mockResolvedValue(true)
  renderGame({ is_open: true, shown_santa: null, player: player(), santa: null }, { onGuess })

  const picker = screen.getByRole('combobox', { name: 'Who is your Santa?' })
  expect(Array.from(picker.options).map((option) => option.value)).toEqual(['', 'p_003', 'p_004'])
  expect(screen.getByText('I like practical gifts.')).toBeTruthy()
  expect(screen.getByText('2 chances left')).toBeTruthy()
  expect(screen.getByLabelText('Incorrect guess for janedoe')).toBeTruthy()

  fireEvent.change(picker, { target: { value: 'p_003' } })
  fireEvent.click(screen.getByRole('button', { name: 'Guess' }))

  await waitFor(() => expect(onGuess).toHaveBeenCalledWith('p_003'))
  await waitFor(() => expect(picker.value).toBe(''))
})

test.each([
  ['solved', 'You found your Santa'],
  ['missed', 'No chances left'],
  ['skipped', 'Your turn was skipped'],
])('player sees the finished %s state without a guess form', (status, message) => {
  renderGame({ is_open: true, shown_santa: null, player: player(status), santa: null })

  expect(screen.getByRole('heading', { name: message })).toBeTruthy()
  expect(screen.queryByRole('combobox', { name: 'Who is your Santa?' })).toBeNull()
})

test('Santa can send a hint, sees sent hints and keeps their identity out of the hint', async () => {
  const onHint = vi.fn().mockResolvedValue(true)
  renderGame(
    {
      is_open: true,
      shown_santa: null,
      player: null,
      santa: {
        giftee_name: 'johndoe',
        status: 'active',
        chances_left: 3,
        guesses: [{ name: 'samdoe', correct: true }],
        hints: ['Choose something useful.'],
        hints_left: 2,
      },
    },
    { onHint },
  )

  expect(screen.getByText('You are Santa for johndoe')).toBeTruthy()
  expect(screen.getByText('Do not name yourself in a hint.')).toBeTruthy()
  expect(screen.getByText('Choose something useful.')).toBeTruthy()
  expect(screen.getByText('2 hints left')).toBeTruthy()
  expect(screen.getByLabelText('Correct guess for samdoe')).toBeTruthy()

  const hint = screen.getByLabelText('Send a hint to your giftee')
  expect(hint.maxLength).toBe(200)
  fireEvent.change(hint, { target: { value: 'Think practical, not flashy.' } })
  fireEvent.click(screen.getByRole('button', { name: 'Send hint' }))

  await waitFor(() => expect(onHint).toHaveBeenCalledWith('Think practical, not flashy.'))
  await waitFor(() => expect(hint.value).toBe(''))
})

test('board shows every player, guess marks and chances', () => {
  renderGame({
    is_open: true,
    shown_santa: null,
    player: null,
    santa: null,
    board: [
      { name: 'johndoe', status: 'active', chances_left: 2, marks: [true, false] },
      { name: 'janedoe', status: 'solved', chances_left: 0, marks: [true] },
    ],
  })

  expect(screen.getByRole('heading', { name: 'Guessing board' })).toBeTruthy()
  expect(screen.getByText('johndoe')).toBeTruthy()
  expect(screen.getByText('janedoe')).toBeTruthy()
  expect(screen.getByLabelText('Guess 1 correct for johndoe')).toBeTruthy()
  expect(screen.getByLabelText('Guess 2 incorrect for johndoe')).toBeTruthy()
  expect(screen.getByText('2 chances left')).toBeTruthy()
})

test('shows the revealed Santa whether the game is open or closed', () => {
  const view = renderGame({ is_open: true, shown_santa: 'samdoe', player: null, santa: null })
  expect(screen.getByRole('heading', { name: 'Your Santa was samdoe' })).toBeTruthy()

  view.unmount()
  renderGame({ is_open: false, shown_santa: 'alexdoe', player: null, santa: null })
  expect(screen.getByRole('heading', { name: 'Your Santa was alexdoe' })).toBeTruthy()
})

test('waits for players when no role or board is available and exposes errors as alerts', () => {
  renderGame(
    { is_open: true, shown_santa: null, player: null, santa: null, board: null },
    { error: new Error('The guessing game is unavailable.') },
  )

  expect(screen.getByRole('heading', { name: 'Waiting for the next players' })).toBeTruthy()
  expect(screen.getByRole('alert').textContent).toBe('The guessing game is unavailable.')
})
