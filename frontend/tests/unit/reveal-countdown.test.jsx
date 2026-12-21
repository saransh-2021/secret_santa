// @vitest-environment jsdom
import { act, cleanup, render, screen } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { Board } from '../../src/features/organizer/reveal-day/board'

afterEach(() => {
  cleanup()
  vi.useRealTimers()
})

test('locked reveal board counts down and reloads at server unlock time', () => {
  vi.useFakeTimers()
  const reload = vi.fn()
  const { rerender } = render(
    <Board
      data={{
        locked: true,
        reveal_at_utc: '2026-12-21T00:00:02Z',
        reveal_at_label: 'Dec 21st at 00:00 UTC',
        server_now_utc: '2026-12-21T00:00:00Z',
        draw_ready: true,
        participant_count: 4,
        pairs: [],
      }}
      download={vi.fn()}
      reload={reload}
    />,
  )

  expect(screen.getByRole('timer')).toBeTruthy()
  expect(screen.queryByRole('button', { name: 'Export pairings' })).toBeNull()
  expect(screen.getByText(/Dec 21st at 00:00 UTC/)).toBeTruthy()

  act(() => vi.advanceTimersByTime(1_000))
  const replacementReload = vi.fn()
  rerender(
    <Board
      data={{
        locked: true,
        reveal_at_utc: '2026-12-21T00:00:02Z',
        reveal_at_label: 'Dec 21st at 00:00 UTC',
        server_now_utc: '2026-12-21T00:00:00Z',
        draw_ready: true,
        participant_count: 4,
        pairs: [],
      }}
      download={vi.fn()}
      reload={replacementReload}
    />,
  )
  act(() => vi.advanceTimersByTime(1_000))

  expect(reload).not.toHaveBeenCalled()
  expect(replacementReload).toHaveBeenCalledOnce()
})
