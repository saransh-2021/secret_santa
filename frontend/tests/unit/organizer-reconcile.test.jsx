// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, test, vi } from 'vitest'
import { ApiProvider } from '../../src/app/providers'
import { Activity } from '../../src/features/organizer/activity'
import { Actions } from '../../src/features/organizer/campaigns/actions'
import { Dashboard } from '../../src/features/organizer/dashboard'
import { Email } from '../../src/features/organizer/email'
import {
  reconcileBoard,
  reconcileEditor,
  reconcileGuessGame,
  reconcileOverview,
} from '../../src/features/organizer/live-reconcile'
import { Editor } from '../../src/features/organizer/pairing-editor/editor'
import { Board } from '../../src/features/organizer/reveal-day/board'
import { Setup } from '../../src/features/organizer/setup'
import { ApiError } from '../../src/shared/api/client'

const renderCounts = vi.hoisted(() => ({}))

vi.mock('react', async (importOriginal) => {
  const actual = await importOriginal()
  return {
    ...actual,
    memo: (Component) => {
      const name = Component.displayName ?? Component.name
      return actual.memo(function MemoTracked(props) {
        renderCounts[name] = (renderCounts[name] ?? 0) + 1
        return <Component {...props} />
      })
    },
  }
})

function makeEntries(count = 10) {
  return Array.from({ length: count }, (_, index) => ({
    giver_id: `p_${String(index + 1).padStart(3, '0')}`,
    giver_name: `Participant ${index + 1}`,
    giver_email: `participant${index + 1}@example.com`,
    status: index === 0 ? 'REVEALED' : 'PENDING',
    dispatched: null,
    received: null,
    reveal_count: index === 0 ? 1 : 0,
    first_revealed_at: index === 0 ? '2026-12-18T10:00:00+00:00' : null,
    last_revealed_at: index === 0 ? '2026-12-18T10:00:00+00:00' : null,
    dispatched_at: null,
    received_at: null,
  }))
}

function makeDashboard(count = 10) {
  return {
    event: {
      event_title: 'Secret Santa',
      budget_label: '1000',
      dispatch_date_label: 'December 24',
      reveal_date_label: 'December 25',
    },
    draw_id: 'draw-1',
    manifest_hash: 'a'.repeat(64),
    integrity_ok: true,
    proof: { single_cycle: true, verified_at: '2026-12-18T10:00:00+00:00' },
    arrival_label: 'December 25',
    message: null,
    entries: makeEntries(count),
    registrations: Array.from({ length: count }, (_, index) => `Participant ${index + 1}`),
    registration_ids: Array.from({ length: count }, (_, index) => `registration-${index + 1}`),
    registration_open: true,
    counts: {
      total_count: count,
      revealed_count: 1,
      pending_count: count - 1,
      fallback_count: 0,
      dispatched_yes_count: 0,
      dispatched_no_count: 0,
      not_dispatched_count: count,
      received_yes_count: 0,
      received_no_count: 0,
      not_received_count: count,
    },
    submissions: { '/toggle-registration': 'submission-1' },
    deliveries: {
      invites: {
        recorded_at: '2026-12-18T10:00:00+00:00',
        queued_count: 0,
        sending_count: 0,
        sent: [],
        failed: [],
        needs_review: [],
        skipped_count: 0,
        arrival_date_label: '',
        include_revealed: false,
      },
    },
    queue_enabled: true,
    queue: {
      oldest_seconds: null,
      checked_at: '2026-12-18T10:00:00+00:00',
      counts: {
        pin: { pending: 0, sending: 0, sent: 0, failed: 0, needs_review: 0 },
      },
      reviews: [],
    },
    email_provider: 'local_worker',
    delivery_mode: 'queue',
    provider_label: 'Local worker',
    provider_ready: true,
    provider_note: null,
    worker_checked_at: '2026-12-18T10:00:00+00:00',
    worker_stale: false,
    receipt_min_dispatched_percent: 50,
    receipt_required_dispatched: 5,
    relay: false,
  }
}

function makeBoard() {
  return {
    event: { event_title: 'Secret Santa' },
    message: null,
    pairs: [
      { giver: 'Ada', recipient: 'Charlie' },
      { giver: 'Bob', recipient: 'Ada' },
      { giver: 'Charlie', recipient: 'Bob' },
    ],
  }
}

function makeEditor() {
  const rows = makeEntries(4).map((entry, index) => ({
    giver_id: entry.giver_id,
    giver: entry.giver_name,
    recipient: `Recipient ${index + 1}`,
    eligible: true,
  }))
  return {
    event: { event_title: 'Secret Santa' },
    message: null,
    rows,
    changes: [],
    confirmation: null,
    only_option: false,
  }
}

function changed(value) {
  return structuredClone(value)
}

function resetCounts() {
  Object.keys(renderCounts).forEach((key) => delete renderCounts[key])
}

afterEach(() => {
  cleanup()
  resetCounts()
})

describe('organizer structural reconciliation', () => {
  test('preserves unchanged overview references while replacing one participant', () => {
    const previous = makeDashboard()
    const incoming = changed(previous)
    incoming.entries[3].status = 'REVEALED'
    incoming.submissions = { '/email-action': 'submission-2' }

    const result = reconcileOverview(previous, incoming)

    expect(result).not.toBe(previous)
    expect(result.entries).not.toBe(previous.entries)
    expect(result.entries[2]).toBe(previous.entries[2])
    expect(result.entries[3]).not.toBe(previous.entries[3])
    expect(result.event).toBe(previous.event)
    expect(result.queue).toBe(previous.queue)
    expect(result.deliveries).toBe(previous.deliveries)
    expect(result.submissions).toEqual({
      '/toggle-registration': 'submission-1',
      '/email-action': 'submission-2',
    })
  })

  test('retains cached emails and submissions only for the same draw', () => {
    const previous = makeDashboard(1)
    const sameDraw = changed(previous)
    sameDraw.entries[0].giver_email = null
    sameDraw.submissions = { '/email-action': 'submission-2' }

    const merged = reconcileOverview(previous, sameDraw)
    expect(merged.entries[0]).toBe(previous.entries[0])
    expect(merged.submissions).toEqual({
      '/toggle-registration': 'submission-1',
      '/email-action': 'submission-2',
    })

    const redraw = changed(previous)
    redraw.draw_id = 'draw-2'
    expect(reconcileOverview(previous, redraw)).toBe(redraw)
  })

  test('preserves unchanged Guess game turns and submission ids', () => {
    const previous = {
      draw_id: 'draw-1',
      group_size: 2,
      chances: 3,
      group: 1,
      turns: [
        { player_giver_id: 'p_001', name: 'johndoe', group: 1, status: 'active' },
        { player_giver_id: 'p_002', name: 'janedoe', group: 1, status: 'active' },
      ],
      submissions: { '/guess-game-action': 'submission-1' },
    }
    const incoming = changed(previous)
    incoming.turns[1].status = 'solved'
    incoming.submissions = {}

    const result = reconcileGuessGame(previous, incoming)

    expect(result.turns[0]).toBe(previous.turns[0])
    expect(result.turns[1]).not.toBe(previous.turns[1])
    expect(result.submissions).toEqual(previous.submissions)
  })

  test('preserves unchanged board, editor, delivery, and review references', () => {
    const board = makeBoard()
    const nextBoard = changed(board)
    nextBoard.pairs[1].recipient = 'Bob'
    const boardResult = reconcileBoard(board, nextBoard)
    expect(boardResult.pairs[0]).toBe(board.pairs[0])
    expect(boardResult.pairs[1]).not.toBe(board.pairs[1])

    const editor = makeEditor()
    const nextEditor = changed(editor)
    nextEditor.rows[2].eligible = false
    const editorResult = reconcileEditor(editor, nextEditor)
    expect(editorResult.rows[1]).toBe(editor.rows[1])
    expect(editorResult.rows[2]).not.toBe(editor.rows[2])

    const overview = makeDashboard()
    overview.queue.reviews = [
      { giver_id: 'p_001', kind: 'invites', draw_id: 'draw-1' },
      { giver_id: 'p_002', kind: 'invites', draw_id: 'draw-1' },
    ]
    const nextOverview = changed(overview)
    nextOverview.deliveries.invites.queued_count = 1
    nextOverview.queue.reviews[1].kind = 'receipt_request'
    const overviewResult = reconcileOverview(overview, nextOverview)
    expect(overviewResult.deliveries.invites).not.toBe(overview.deliveries.invites)
    expect(overviewResult.queue.reviews[0]).toBe(overview.queue.reviews[0])
    expect(overviewResult.queue.reviews[1]).not.toBe(overview.queue.reviews[1])
  })
})

describe('memoized organizer leaves', () => {
  test('renders only the changed overview metric card', () => {
    const onOpenEmail = vi.fn()
    const previous = makeDashboard()
    const view = render(<Dashboard data={previous} onOpenEmail={onOpenEmail} />)
    expect(screen.getByText('Unwrapped').parentElement.classList).not.toContain(
      'organizer-cell-updated',
    )
    resetCounts()
    const incoming = changed(previous)
    incoming.counts.revealed_count += 1
    incoming.counts.pending_count -= 1

    view.rerender(
      <Dashboard data={reconcileOverview(previous, incoming)} onOpenEmail={onOpenEmail} />,
    )

    expect(renderCounts.OverviewMetric).toBe(1)
    expect(screen.getByText('Unwrapped').parentElement.classList).toContain(
      'organizer-cell-updated',
    )
    expect(renderCounts.IntegrityBand).toBeUndefined()
    expect(renderCounts.EmailAttentionBand).toBeUndefined()
  })

  test('renders only the changed participant row', () => {
    const previous = makeDashboard()
    const download = vi.fn()
    const view = render(<Activity data={previous} download={download} />)
    resetCounts()
    const incoming = changed(previous)
    incoming.entries[4].status = 'REVEALED'

    view.rerender(<Activity data={reconcileOverview(previous, incoming)} download={download} />)

    expect(renderCounts.ActivityParticipantRow).toBe(1)
  })

  test('keeps duplicate registration names on distinct stable keys', () => {
    const previous = makeDashboard(2)
    previous.registrations = ['Duplicate name', 'Duplicate name']
    previous.registration_ids = ['registration-a', 'registration-b']
    const errors = vi.spyOn(console, 'error').mockImplementation(() => {})
    const download = vi.fn()
    const submit = vi.fn()
    const view = render(<Setup data={previous} download={download} submit={submit} busy={false} />)
    resetCounts()
    const incoming = changed(previous)
    incoming.registrations[1] = 'Updated duplicate'

    view.rerender(
      <Setup
        data={reconcileOverview(previous, incoming)}
        download={download}
        submit={submit}
        busy={false}
      />,
    )

    expect(screen.getAllByText('Duplicate name')).toHaveLength(1)
    expect(screen.getByText('Updated duplicate')).toBeTruthy()
    expect(renderCounts.RegistrationRow).toBe(1)
    expect(errors.mock.calls.flat().join(' ')).not.toContain('same key')
    errors.mockRestore()
  })

  test('preserves setup controls while rendering only a new registration row', () => {
    const previous = makeDashboard()
    const download = vi.fn()
    const submit = vi.fn()
    const view = render(<Setup data={previous} download={download} submit={submit} busy={false} />)
    const search = screen.getByRole('searchbox', { name: 'Filter registered participants' })
    fireEvent.change(search, { target: { value: 'participant' } })
    const force = screen.getAllByRole('checkbox', { name: /Replace active draw/ })[0]
    fireEvent.click(force)
    resetCounts()
    const incoming = changed(previous)
    incoming.registrations.push('Participant 11')

    view.rerender(
      <Setup
        data={reconcileOverview(previous, incoming)}
        download={download}
        submit={submit}
        busy={false}
      />,
    )

    expect(search.value).toBe('participant')
    expect(force.checked).toBe(true)
    expect(renderCounts.RegistrationRow).toBe(1)
  })

  test('preserves revealed board rows by giver across refreshes', () => {
    const previous = makeBoard()
    const download = vi.fn()
    const view = render(<Board data={previous} download={download} />)
    fireEvent.click(screen.getByRole('button', { name: 'Reveal Ada' }))
    expect(screen.getByRole('button', { name: 'Hide Ada' })).toBeTruthy()
    resetCounts()
    const incoming = changed(previous)
    incoming.pairs[1].recipient = 'Drew'

    view.rerender(<Board data={reconcileBoard(previous, incoming)} download={download} />)

    expect(screen.getByRole('button', { name: 'Hide Drew' })).toBeTruthy()
    expect(renderCounts.PairingRow).toBe(1)
  })

  test('preserves email controls while rendering only the changed campaign row', () => {
    const previous = makeDashboard()
    const download = vi.fn()
    const submit = vi.fn()
    const view = render(<Email data={previous} download={download} submit={submit} />)
    fireEvent.change(screen.getByRole('combobox', { name: 'Campaign' }), {
      target: { value: 'receipt_request' },
    })
    fireEvent.change(screen.getByRole('combobox', { name: 'Delivery' }), {
      target: { value: 'queue' },
    })
    fireEvent.change(screen.getByRole('textbox', { name: 'Expected arrival (optional)' }), {
      target: { value: 'December 24' },
    })
    fireEvent.click(screen.getByRole('checkbox', { name: 'Send early anyway' }))
    resetCounts()
    const incoming = changed(previous)
    incoming.deliveries.invites.queued_count = 2

    view.rerender(
      <Email data={reconcileOverview(previous, incoming)} download={download} submit={submit} />,
    )

    expect(screen.getByRole('combobox', { name: 'Campaign' }).value).toBe('receipt_request')
    expect(screen.getByRole('combobox', { name: 'Delivery' }).value).toBe('queue')
    expect(screen.getByRole('textbox', { name: 'Expected arrival (optional)' }).value).toBe(
      'December 24',
    )
    expect(screen.getByRole('checkbox', { name: 'Send early anyway' }).checked).toBe(true)
    expect(renderCounts.CampaignResultRow).toBe(1)
  })

  test('renders only the changed queue or review row during Email reconciliation', () => {
    const previous = makeDashboard()
    previous.queue.reviews = [
      { giver_id: 'p_001', kind: 'invites', draw_id: 'draw-1' },
      { giver_id: 'p_002', kind: 'invites', draw_id: 'draw-1' },
    ]
    const download = vi.fn()
    const submit = vi.fn()
    const view = render(<Email data={previous} download={download} submit={submit} />)
    resetCounts()
    const queueUpdate = changed(previous)
    queueUpdate.queue.counts.pin.pending = 2
    const reconciledQueue = reconcileOverview(previous, queueUpdate)
    view.rerender(<Email data={reconciledQueue} download={download} submit={submit} />)
    expect(renderCounts.QueueKindRow).toBe(1)
    expect(renderCounts.ReviewRow).toBeUndefined()

    resetCounts()
    const reviewUpdate = changed(queueUpdate)
    reviewUpdate.queue.reviews[1].kind = 'receipt_request'
    view.rerender(
      <Email
        data={reconcileOverview(reconciledQueue, reviewUpdate)}
        download={download}
        submit={submit}
      />,
    )
    expect(renderCounts.QueueKindRow).toBeUndefined()
    expect(renderCounts.ReviewRow).toBe(1)
  })

  test('preserves reveal tool controls during data reconciliation', () => {
    const previous = makeDashboard()
    const submit = vi.fn()
    const view = render(<Actions data={previous} submit={submit} />)
    fireEvent.change(screen.getAllByRole('combobox', { name: 'Participant' })[0], {
      target: { value: 'p_002' },
    })
    fireEvent.click(
      screen.getByRole('checkbox', {
        name: 'I sent this participant their match outside the app.',
      }),
    )
    fireEvent.change(screen.getByRole('combobox', { name: 'Reset scope' }), {
      target: { value: 'single' },
    })
    fireEvent.change(screen.getAllByRole('combobox', { name: 'Participant' })[1], {
      target: { value: 'p_003' },
    })
    const incoming = changed(previous)
    incoming.deliveries.invites.queued_count = 2

    view.rerender(<Actions data={reconcileOverview(previous, incoming)} submit={submit} />)

    expect(screen.getAllByRole('combobox', { name: 'Participant' })[0].value).toBe('p_002')
    expect(
      screen.getByRole('checkbox', {
        name: 'I sent this participant their match outside the app.',
      }).checked,
    ).toBe(true)
    expect(screen.getByRole('combobox', { name: 'Reset scope' }).value).toBe('single')
    expect(screen.getAllByRole('combobox', { name: 'Participant' })[1].value).toBe('p_003')
  })

  test('preserves editor shortlist and renders only the changed pairing row', () => {
    const previous = makeEditor()
    const complete = vi.fn()
    const signIn = vi.fn()
    const api = { submit: vi.fn() }
    const view = render(
      <ApiProvider.Provider value={api}>
        <Editor data={previous} complete={complete} signIn={signIn} />
      </ApiProvider.Provider>,
    )
    fireEvent.change(screen.getByRole('combobox', { name: 'Eligible giver' }), {
      target: { value: 'p_001' },
    })
    fireEvent.click(screen.getByRole('radio', { name: 'Shortlist' }))
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search recipients' }), {
      target: { value: 'Participant 4' },
    })
    fireEvent.click(screen.getByRole('checkbox', { name: /Participant 4/ }))
    fireEvent.change(screen.getByRole('searchbox', { name: 'Find a giver or recipient' }), {
      target: { value: 'Participant 2' },
    })
    resetCounts()
    const incoming = changed(previous)
    incoming.rows[1].eligible = false

    view.rerender(
      <ApiProvider.Provider value={api}>
        <Editor data={reconcileEditor(previous, incoming)} complete={complete} signIn={signIn} />
      </ApiProvider.Provider>,
    )

    expect(screen.getByRole('combobox', { name: 'Eligible giver' }).value).toBe('p_001')
    expect(screen.getByRole('searchbox', { name: 'Search recipients' }).value).toBe('Participant 4')
    expect(screen.getByRole('checkbox', { name: /Participant 4/ }).checked).toBe(true)
    expect(screen.getByRole('searchbox', { name: 'Find a giver or recipient' }).value).toBe(
      'Participant 2',
    )
    expect(renderCounts.PairingEditorRow).toBe(1)
  })

  test('preserves an active three-way swap preview during data reconciliation', async () => {
    const previous = makeEditor()
    const api = {
      submit: vi.fn().mockResolvedValue({
        changes: [[previous.rows[0], 'Recipient 4']],
        confirmation: 'confirmation-proof',
        only_option: true,
      }),
    }
    const view = render(
      <ApiProvider.Provider value={api}>
        <Editor data={previous} complete={vi.fn()} signIn={vi.fn()} />
      </ApiProvider.Provider>,
    )
    fireEvent.change(screen.getByRole('combobox', { name: 'Eligible giver' }), {
      target: { value: 'p_001' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Generate preview' }))
    await waitFor(() => expect(screen.getByText('Review three-way swap')).toBeTruthy())

    const incoming = changed(previous)
    incoming.rows[3].recipient = 'Updated recipient'
    view.rerender(
      <ApiProvider.Provider value={api}>
        <Editor data={reconcileEditor(previous, incoming)} complete={vi.fn()} signIn={vi.fn()} />
      </ApiProvider.Provider>,
    )

    expect(screen.getByText('Review three-way swap')).toBeTruthy()
    expect(screen.getByText('Recipient 4')).toBeTruthy()
  })

  test('a preview conflict clears the three-way swap while preserving the original error', async () => {
    const data = makeEditor()
    const api = {
      submit: vi
        .fn()
        .mockResolvedValueOnce({
          changes: [[data.rows[0], 'Recipient 4']],
          confirmation: 'confirmation-proof',
          only_option: true,
        })
        .mockRejectedValueOnce(new ApiError('Pairings changed.', 409)),
    }
    const signIn = vi.fn()
    render(
      <ApiProvider.Provider value={api}>
        <Editor data={data} complete={vi.fn()} signIn={signIn} />
      </ApiProvider.Provider>,
    )
    fireEvent.change(screen.getByRole('combobox', { name: 'Eligible giver' }), {
      target: { value: 'p_001' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Generate preview' }))
    await screen.findByText('Review three-way swap')

    fireEvent.click(screen.getByRole('button', { name: 'Confirm swap' }))

    await screen.findByRole('alert')
    expect(screen.getByRole('alert').textContent).toBe('Pairings changed.')
    expect(screen.queryByText('Review three-way swap')).toBeNull()
    expect(screen.getByText('Private pairing editor')).toBeTruthy()
    expect(signIn).not.toHaveBeenCalled()
  })
})
