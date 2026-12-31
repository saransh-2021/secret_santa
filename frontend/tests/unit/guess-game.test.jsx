// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { GuessGame } from '../../src/features/organizer/guess-game'
import {
  actions,
  guessGameActions,
  organizerRoutes,
  pages,
} from '../../src/features/organizer/routes'

function data(overrides = {}) {
  return {
    draw_ready: true,
    is_open: true,
    group_size: 2,
    chances: 3,
    group: 1,
    max_group: 3,
    turns: [
      {
        player_giver_id: 'p_001',
        name: 'johndoe',
        group: 1,
        status: 'active',
        chances_left: 2,
        marks: [false, true],
        hint_count: 1,
        hints_left: 2,
        shown_santa_giver_id: null,
        shown_santa_name: null,
      },
    ],
    submissions: {
      [actions.guessGameAction]: 'guess-game-token',
    },
    ...overrides,
  }
}

afterEach(cleanup)

describe('organizer Guess game tab', () => {
  test('route renders a Guess game tab and view', () => {
    expect(pages.guessGame).toBe('/guess-game')
    expect(actions.guessGameAction).toBe('/guess-game-action')
    expect(organizerRoutes[pages.guessGame]).toEqual(
      expect.objectContaining({
        label: 'Guess game',
        tab: 'guess-game',
        view: 'guess-game',
      }),
    )

    render(<GuessGame data={data()} submit={vi.fn()} busy={false} />)
    expect(screen.getByRole('heading', { name: 'Guess game' })).toBeTruthy()
  })

  test('Pick is disabled while closed or while a current turn is active', () => {
    const submit = vi.fn()
    const closed = render(
      <GuessGame data={data({ is_open: false })} submit={submit} busy={false} />,
    )
    expect(screen.getByRole('button', { name: 'Pick next players' }).disabled).toBe(true)
    closed.unmount()

    render(<GuessGame data={data()} submit={submit} busy={false} />)
    expect(screen.getByRole('button', { name: 'Pick next players' }).disabled).toBe(true)

    expect(screen.getByText('johndoe')).toBeTruthy()
    expect(screen.getByText('Active')).toBeTruthy()
  })

  test('Pick is enabled after the current group finishes', () => {
    render(
      <GuessGame
        data={data({
          turns: [
            {
              ...data().turns[0],
              status: 'missed',
              chances_left: 0,
            },
          ],
        })}
        submit={vi.fn()}
        busy={false}
      />,
    )

    expect(screen.getByRole('button', { name: 'Pick next players' }).disabled).toBe(false)
  })

  test('settings and turn actions send the exact action values and fields', () => {
    const submit = vi.fn()
    const view = render(<GuessGame data={data()} submit={submit} busy={false} />)

    fireEvent.change(screen.getByLabelText('Group size'), { target: { value: '2' } })
    fireEvent.change(screen.getByLabelText('Chances'), { target: { value: '4' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save settings' }))

    expect(submit.mock.calls[0][0]).toBe(actions.guessGameAction)
    expect(submit.mock.calls[0][1].get('action')).toBe(guessGameActions.settings)
    expect(submit.mock.calls[0][1].get('group_size')).toBe('2')
    expect(submit.mock.calls[0][1].get('chances')).toBe('4')

    const finished = {
      ...data().turns[0],
      status: 'missed',
      chances_left: 0,
    }
    submit.mockClear()
    view.rerender(<GuessGame data={data({ turns: [finished] })} submit={submit} busy={false} />)
    fireEvent.click(screen.getByRole('button', { name: 'Pick next players' }))
    expect(submit.mock.calls[0][1].get('action')).toBe(guessGameActions.pickNext)

    view.rerender(<GuessGame data={data()} submit={submit} busy={false} />)
    submit.mockClear()
    fireEvent.click(screen.getByRole('button', { name: 'Add chance for johndoe' }))
    expect(submit.mock.calls[0][1].get('action')).toBe(guessGameActions.addChance)
    expect(submit.mock.calls[0][1].get('player_giver_id')).toBe('p_001')

    submit.mockClear()
    fireEvent.click(screen.getByRole('button', { name: 'Skip johndoe' }))
    expect(submit.mock.calls[0][1].get('action')).toBe(guessGameActions.skip)
    expect(submit.mock.calls[0][1].get('player_giver_id')).toBe('p_001')
  })

  test('closed and open controls send start and end actions', () => {
    const submit = vi.fn()
    const closed = render(
      <GuessGame data={data({ is_open: false })} submit={submit} busy={false} />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Start' }))
    expect(submit.mock.calls[0][1].get('action')).toBe(guessGameActions.start)
    closed.unmount()

    submit.mockClear()
    render(<GuessGame data={data()} submit={submit} busy={false} />)
    fireEvent.click(screen.getByRole('button', { name: 'End' }))
    expect(screen.getByRole('dialog', { name: 'End guessing game' })).toBeTruthy()
    expect(submit).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: 'Confirm end' }))
    expect(submit).toHaveBeenCalledOnce()
    expect(submit.mock.calls[0][1].get('action')).toBe(guessGameActions.end)
  })

  test('missed earlier turns show Santa actions and names only after reveal', () => {
    const submit = vi.fn()
    render(
      <GuessGame
        data={data({
          group: 2,
          turns: [
            {
              player_giver_id: 'p_002',
              name: 'janedoe',
              group: 1,
              status: 'missed',
              chances_left: 0,
              marks: [false, false],
              hint_count: 0,
              hints_left: 3,
              shown_santa_giver_id: null,
              shown_santa_name: null,
            },
            {
              player_giver_id: 'p_003',
              name: 'alexroe',
              group: 1,
              status: 'missed',
              chances_left: 0,
              marks: [false],
              hint_count: 0,
              hints_left: 3,
              shown_santa_giver_id: 'p_004',
              shown_santa_name: 'johndoe',
            },
          ],
        })}
        submit={submit}
        busy={false}
      />,
    )

    fireEvent.click(screen.getByRole('button', { name: 'Show Santa for janedoe' }))
    expect(screen.getByRole('dialog', { name: 'Show Santa for janedoe' })).toBeTruthy()
    expect(submit).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Confirm show Santa' }))

    expect(submit.mock.calls[0][1].get('action')).toBe(guessGameActions.showSanta)
    expect(submit.mock.calls[0][1].get('player_giver_id')).toBe('p_002')

    submit.mockClear()
    fireEvent.click(screen.getByRole('button', { name: 'Show all missed Santas' }))
    expect(screen.getByRole('dialog', { name: 'Show all missed Santas' })).toBeTruthy()
    expect(submit).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Confirm show all missed Santas' }))
    expect(submit.mock.calls[0][1].get('action')).toBe(guessGameActions.showAllSantas)

    expect(screen.getByText('johndoe')).toBeTruthy()
  })

  test('errors are rendered accessibly and busy disables actions', () => {
    render(
      <GuessGame
        data={data()}
        submit={vi.fn()}
        busy={true}
        error={{ message: 'Could not save the game action.' }}
      />,
    )

    expect(screen.getByRole('alert').textContent).toContain('Could not save the game action.')
    expect(screen.getByRole('button', { name: 'End' }).disabled).toBe(true)
    expect(screen.getByRole('button', { name: 'Pick next players' }).disabled).toBe(true)
  })
})
