// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'
import { actions } from '../../src/features/organizer/routes'
import {
  registrationRowActions,
  registrationRowModes,
  Setup,
} from '../../src/features/organizer/setup'

const firstHandle = ['jane', 'doe'].join('')
const secondHandle = ['john', 'doe'].join('')
const updatedHandle = ['alex', 'roe'].join('')
const activeDrawId = 'ss-20261225-abcdef'

test('organizer registration row constants are frozen and explicit', () => {
  expect(registrationRowModes).toEqual({ idle: 'idle', rename: 'rename', remove: 'remove' })
  expect(registrationRowActions).toEqual({
    rename: 'rename',
    delete: 'delete',
    open: 'open',
    close: 'close',
  })
  expect(Object.isFrozen(registrationRowModes)).toBe(true)
  expect(Object.isFrozen(registrationRowActions)).toBe(true)
})

function setupData(overrides = {}) {
  return {
    registration_open: true,
    draw_id: null,
    registrations: [firstHandle, secondHandle],
    registration_ids: ['p_001', 'p_002'],
    entries: [],
    ...overrides,
  }
}

afterEach(cleanup)

test.each([true, false])(
  'pre-draw curation works when registration_open is %s',
  async (registrationOpen) => {
    const submit = vi.fn().mockResolvedValue(undefined)
    render(
      <Setup
        data={setupData({ registration_open: registrationOpen })}
        download={vi.fn()}
        submit={submit}
        busy={false}
      />,
    )

    for (const handle of [firstHandle, secondHandle]) {
      expect(screen.getByRole('button', { name: `Rename ${handle}` })).toBeTruthy()
      expect(screen.getByRole('button', { name: `Remove ${handle}` })).toBeTruthy()
    }

    fireEvent.click(screen.getByRole('button', { name: `Rename ${secondHandle}` }))
    const renameInput = screen.getByRole('textbox', {
      name: `New name for ${secondHandle}`,
    })
    expect(renameInput.value).toBe(secondHandle)
    expect(screen.getByRole('button', { name: `Save name for ${secondHandle}` })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: `Cancel rename for ${secondHandle}` }))
    expect(screen.queryByRole('textbox', { name: `New name for ${secondHandle}` })).toBeNull()
    expect(screen.getByRole('button', { name: `Rename ${secondHandle}` })).toBeTruthy()
    expect(submit).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: `Rename ${secondHandle}` }))
    fireEvent.change(screen.getByRole('textbox', { name: `New name for ${secondHandle}` }), {
      target: { value: updatedHandle },
    })
    fireEvent.click(screen.getByRole('button', { name: `Save name for ${secondHandle}` }))
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
    expect(submit.mock.calls[0][0]).toBe(actions.registrationEntry)
    expect(Object.fromEntries(submit.mock.calls[0][1].entries())).toEqual({
      action: registrationRowActions.rename,
      giver_id: 'p_002',
      expected_name: secondHandle,
      name: updatedHandle,
    })

    fireEvent.click(screen.getByRole('button', { name: `Remove ${firstHandle}` }))
    expect(screen.getByRole('button', { name: `Confirm remove ${firstHandle}` })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: `Cancel remove ${firstHandle}` }))
    expect(submit).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getByRole('button', { name: `Remove ${firstHandle}` }))
    fireEvent.click(screen.getByRole('button', { name: `Confirm remove ${firstHandle}` }))
    await waitFor(() => expect(submit).toHaveBeenCalledTimes(2))
    expect(submit.mock.calls[1][0]).toBe(actions.registrationEntry)
    expect(Object.fromEntries(submit.mock.calls[1][1].entries())).toEqual({
      action: registrationRowActions.delete,
      giver_id: 'p_001',
      expected_name: firstHandle,
    })
  },
)

test('active draw locks rows and requires explicit registration reopen confirmation', async () => {
  const submit = vi.fn().mockResolvedValue(undefined)
  render(
    <Setup
      data={setupData({ registration_open: false, draw_id: activeDrawId })}
      download={vi.fn()}
      submit={submit}
      busy={false}
    />,
  )

  expect(screen.queryAllByRole('button', { name: /^(Rename|Remove) / })).toHaveLength(0)
  fireEvent.click(screen.getByRole('button', { name: 'Open registration' }))
  expect(submit).not.toHaveBeenCalled()
  const confirmation = screen.getByLabelText('Confirm reopening registration')
  expect(confirmation.textContent).toContain(activeDrawId)
  expect(screen.getByRole('button', { name: 'Confirm reopen' })).toBeTruthy()
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  expect(screen.queryByLabelText('Confirm reopening registration')).toBeNull()
  expect(submit).not.toHaveBeenCalled()

  fireEvent.click(screen.getByRole('button', { name: 'Open registration' }))
  fireEvent.click(screen.getByRole('button', { name: 'Confirm reopen' }))
  await waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
  expect(submit.mock.calls[0][0]).toBe(actions.toggle)
  expect(Object.fromEntries(submit.mock.calls[0][1].entries())).toEqual({
    action: registrationRowActions.open,
    force_reopen: 'true',
  })
})

test('pre-draw registration opens immediately without force confirmation', async () => {
  const submit = vi.fn().mockResolvedValue(undefined)
  render(
    <Setup
      data={setupData({ registration_open: false, draw_id: null })}
      download={vi.fn()}
      submit={submit}
      busy={false}
    />,
  )

  fireEvent.click(screen.getByRole('button', { name: 'Open registration' }))
  await waitFor(() => expect(submit).toHaveBeenCalledTimes(1))
  expect(submit.mock.calls[0][0]).toBe(actions.toggle)
  expect(Object.fromEntries(submit.mock.calls[0][1].entries())).toEqual({
    action: registrationRowActions.open,
  })
  expect(screen.queryByLabelText('Confirm reopening registration')).toBeNull()
})

test('active draw fallback roster remains read-only while registration is open', () => {
  render(
    <Setup
      data={setupData({
        registration_open: true,
        draw_id: activeDrawId,
        registrations: [],
        registration_ids: [],
        entries: [{ giver_id: 'p_001', giver_name: secondHandle }],
      })}
      download={vi.fn()}
      submit={vi.fn()}
      busy={false}
    />,
  )

  expect(screen.getByText(secondHandle)).toBeTruthy()
  expect(screen.queryAllByRole('button', { name: /^(Rename|Remove) / })).toHaveLength(0)
})
