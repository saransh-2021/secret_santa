import { useEffect, useRef, useState } from 'react'
import { Check, Eye, Plus, Save, SkipForward, X } from 'lucide-react'
import { StatusPill } from '../../shared/ui/status-pill'
import { actions, guessGameActions } from './routes'

const statusDetails = {
  active: { label: 'Active', tone: 'info' },
  solved: { label: 'Solved', tone: 'good' },
  missed: { label: 'Missed', tone: 'rose' },
  skipped: { label: 'Skipped', tone: 'slate' },
}

function configFrom(data) {
  return {
    groupSize: String(data.group_size),
    chances: String(data.chances),
  }
}

function GuessGameConfirmDialog({ confirmation, busy, onCancel, onConfirm }) {
  const dialog = useRef(null)
  const titleId = 'guess-game-confirm-title'
  useEffect(() => {
    const element = dialog.current
    if (!element) return undefined
    if (!element.open) {
      if (typeof element.showModal === 'function') element.showModal()
      else element.setAttribute('open', '')
    }
    function cancel(event) {
      event.preventDefault()
      if (!busy) onCancel()
    }
    element.addEventListener('cancel', cancel)
    return () => element.removeEventListener('cancel', cancel)
  }, [busy, onCancel])

  return (
    <dialog ref={dialog} aria-labelledby={titleId} aria-modal="true" className="app-dialog">
      <div className="app-dialog-heading">
        <h3 className="min-w-0 break-words" id={titleId}>
          {confirmation.title}
        </h3>
        <button
          aria-label="Close confirmation"
          className="icon-button"
          disabled={busy}
          title="Close confirmation"
          type="button"
          onClick={onCancel}
        >
          <X aria-hidden="true" />
        </button>
      </div>
      <p className="break-words py-4 text-sm text-(--organizer-muted)">
        {confirmation.description}
      </p>
      <div className="flex flex-wrap justify-end gap-2">
        <button className="secondary" disabled={busy} type="button" onClick={onCancel}>
          Cancel
        </button>
        <button disabled={busy} type="button" onClick={onConfirm}>
          <Check aria-hidden="true" />
          {confirmation.confirmLabel}
        </button>
      </div>
    </dialog>
  )
}

function TurnStatus({ status }) {
  const details = statusDetails[status] ?? { label: status, tone: 'slate' }
  return <StatusPill tone={details.tone}>{details.label}</StatusPill>
}

function Marks({ turn }) {
  return (
    <div aria-label={`${turn.name} guess marks`} className="flex justify-center gap-1.5">
      {turn.marks.map((correct, index) => (
        <span
          aria-label={correct ? `Guess ${index + 1} correct` : `Guess ${index + 1} incorrect`}
          className={correct ? 'text-pine' : 'text-[#941f2d]'}
          key={`${turn.player_giver_id}-${index}`}
        >
          {correct ? <Check aria-hidden="true" /> : <X aria-hidden="true" />}
        </span>
      ))}
    </div>
  )
}

function TurnActions({ turn, busy, onAddChance, onSkip }) {
  return (
    <div className="flex flex-wrap justify-center gap-2">
      <button
        aria-label={`Add chance for ${turn.name}`}
        className="secondary"
        disabled={
          busy || !['active', 'missed'].includes(turn.status) || Boolean(turn.shown_santa_name)
        }
        type="button"
        onClick={() => onAddChance(turn)}
      >
        <Plus aria-hidden="true" />
        <span className="hidden sm:inline">+1 chance</span>
      </button>
      <button
        aria-label={`Skip ${turn.name}`}
        className="secondary"
        disabled={busy || turn.status !== 'active'}
        type="button"
        onClick={() => onSkip(turn)}
      >
        <SkipForward aria-hidden="true" />
        <span className="hidden sm:inline">Skip</span>
      </button>
    </div>
  )
}

export function GuessGame({ data, submit, busy = false, error, onDraftChange }) {
  const initialConfig = configFrom(data)
  const [config, setConfig] = useState(initialConfig)
  const [baseline, setBaseline] = useState(initialConfig)
  const [confirmation, setConfirmation] = useState(null)
  const dirty = config.groupSize !== baseline.groupSize || config.chances !== baseline.chances
  useEffect(() => {
    if (dirty) return
    const incoming = configFrom(data)
    setBaseline(incoming)
    setConfig(incoming)
  }, [data, dirty])
  useEffect(() => {
    onDraftChange?.(dirty || Boolean(confirmation))
  }, [confirmation, dirty, onDraftChange])
  useEffect(() => () => onDraftChange?.(false), [onDraftChange])

  const currentTurns = data.turns.filter((turn) => turn.group === data.group)
  const earlierTurns = data.turns.filter((turn) => turn.group !== data.group)
  const hasActiveTurn = currentTurns.some((turn) => turn.status === 'active')
  const revealableTurns = earlierTurns.filter(
    (turn) => turn.status === 'missed' && !turn.shown_santa_name,
  )

  function runAction(action, fields = {}) {
    const form = new FormData()
    form.set('action', action)
    for (const [name, value] of Object.entries(fields)) form.set(name, String(value))
    submit(actions.guessGameAction, form)
  }

  function saveSettings(event) {
    event.preventDefault()
    if (!dirty) return
    runAction(guessGameActions.settings, {
      group_size: config.groupSize,
      chances: config.chances,
    })
  }

  function askToShowSanta(turn) {
    setConfirmation({
      action: guessGameActions.showSanta,
      confirmLabel: 'Confirm show Santa',
      description: `This reveals ${turn.name}'s Santa in this organizer view and to ${turn.name}.`,
      fields: { player_giver_id: turn.player_giver_id },
      title: `Show Santa for ${turn.name}`,
    })
  }

  function askToShowAllSantas() {
    setConfirmation({
      action: guessGameActions.showAllSantas,
      confirmLabel: 'Confirm show all missed Santas',
      description: 'This reveals every currently missed Santa in the earlier turns.',
      fields: {},
      title: 'Show all missed Santas',
    })
  }

  function askToEnd() {
    setConfirmation({
      action: guessGameActions.end,
      confirmLabel: 'Confirm end',
      description: 'The current guessing game will close. Turn history stays available.',
      fields: {},
      title: 'End guessing game',
    })
  }

  return (
    <div className="organizer-detail-page space-y-5">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h2>Guess game</h2>
          <p className="mt-1 text-sm text-(--organizer-muted)">
            {data.is_open
              ? `Group ${data.group} is in progress. ${data.chances} chances per player.`
              : 'The guessing game is closed.'}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <StatusPill tone={data.is_open ? 'good' : 'slate'}>
            {data.is_open ? 'Open' : 'Closed'}
          </StatusPill>
          {data.is_open ? (
            <button className="secondary" disabled={busy} type="button" onClick={askToEnd}>
              End
            </button>
          ) : (
            <button
              disabled={busy || !data.draw_ready}
              type="button"
              onClick={() => runAction(guessGameActions.start)}
            >
              Start
            </button>
          )}
        </div>
      </div>

      {error && <p role="alert">{error.message}</p>}

      {!data.draw_ready && (
        <section className="organizer-card">
          <h3>Draw not ready</h3>
          <p className="mt-1 text-sm text-(--organizer-muted)">
            Create the Secret Santa draw before opening the guessing game.
          </p>
        </section>
      )}

      <section className="organizer-card space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h3>Game settings</h3>
          <span className="text-xs text-(--organizer-muted)">
            {dirty ? 'Unsaved changes' : 'Current settings'}
          </span>
        </div>
        <form aria-label="Guess game settings" className="block" onSubmit={saveSettings}>
          <div className="grid gap-4 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto] sm:items-end">
            <label>
              Group size
              <input
                aria-label="Group size"
                max={data.max_group}
                min="1"
                required
                type="number"
                value={config.groupSize}
                onChange={(event) =>
                  setConfig((current) => ({ ...current, groupSize: event.target.value }))
                }
              />
            </label>
            <label>
              Chances
              <input
                aria-label="Chances"
                max="10"
                min="1"
                required
                type="number"
                value={config.chances}
                onChange={(event) =>
                  setConfig((current) => ({ ...current, chances: event.target.value }))
                }
              />
            </label>
            <button disabled={busy || !dirty || !data.draw_ready}>
              <Save aria-hidden="true" />
              Save settings
            </button>
          </div>
        </form>
      </section>

      <section className="organizer-card space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h3>Current group</h3>
            <p className="text-sm text-(--organizer-muted)">
              Group {data.group} of up to {data.max_group}
            </p>
          </div>
          <button
            disabled={busy || !data.is_open || hasActiveTurn || !data.draw_ready}
            type="button"
            onClick={() => runAction(guessGameActions.pickNext)}
          >
            Pick next players
          </button>
        </div>

        {currentTurns.length ? (
          <div className="organizer-table-wrap">
            <table className="reveal-table min-w-2xl">
              <thead>
                <tr>
                  <th>Name</th>
                  <th>Status</th>
                  <th>Marks</th>
                  <th>Chances left</th>
                  <th>Hints sent</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {currentTurns.map((turn) => (
                  <tr key={turn.player_giver_id}>
                    <td className="font-semibold">{turn.name}</td>
                    <td>
                      <TurnStatus status={turn.status} />
                    </td>
                    <td>
                      <Marks turn={turn} />
                    </td>
                    <td>{turn.chances_left}</td>
                    <td>{turn.hint_count}</td>
                    <td>
                      <TurnActions
                        turn={turn}
                        busy={busy || !data.is_open}
                        onAddChance={(selected) =>
                          runAction(guessGameActions.addChance, {
                            player_giver_id: selected.player_giver_id,
                          })
                        }
                        onSkip={(selected) =>
                          runAction(guessGameActions.skip, {
                            player_giver_id: selected.player_giver_id,
                          })
                        }
                      />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="text-sm text-(--organizer-muted)">No players picked for this group.</p>
        )}
      </section>

      <section className="organizer-card space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <h3>Earlier turns</h3>
          <button
            aria-label="Show all missed Santas"
            className="secondary"
            disabled={busy || revealableTurns.length === 0}
            type="button"
            onClick={askToShowAllSantas}
          >
            <Eye aria-hidden="true" />
            Show all missed Santas
          </button>
        </div>
        {earlierTurns.length ? (
          <div className="organizer-table-wrap">
            <table className="reveal-table min-w-xl">
              <thead>
                <tr>
                  <th>Group</th>
                  <th>Name</th>
                  <th>Status</th>
                  <th>Actions</th>
                  <th>Santa</th>
                </tr>
              </thead>
              <tbody>
                {earlierTurns.map((turn) => (
                  <tr key={turn.player_giver_id}>
                    <td>{turn.group}</td>
                    <td className="font-semibold">{turn.name}</td>
                    <td>
                      <TurnStatus status={turn.status} />
                    </td>
                    <td>
                      <div className="flex flex-wrap justify-center gap-2">
                        {turn.status === 'missed' && !turn.shown_santa_name && (
                          <button
                            aria-label={`Add chance for ${turn.name}`}
                            className="secondary"
                            disabled={busy}
                            type="button"
                            onClick={() =>
                              runAction(guessGameActions.addChance, {
                                player_giver_id: turn.player_giver_id,
                              })
                            }
                          >
                            <Plus aria-hidden="true" />
                            +1 chance
                          </button>
                        )}
                        {turn.status === 'missed' && !turn.shown_santa_name && (
                          <button
                            aria-label={`Show Santa for ${turn.name}`}
                            className="secondary"
                            disabled={busy}
                            type="button"
                            onClick={() => askToShowSanta(turn)}
                          >
                            <Eye aria-hidden="true" />
                            Show Santa
                          </button>
                        )}
                      </div>
                    </td>
                    <td className="font-semibold">
                      {turn.shown_santa_name ??
                        (turn.status === 'missed' ? 'Hidden' : 'Not needed')}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="text-sm text-(--organizer-muted)">No earlier turns yet.</p>
        )}
      </section>

      {confirmation && (
        <GuessGameConfirmDialog
          confirmation={confirmation}
          busy={busy}
          onCancel={() => setConfirmation(null)}
          onConfirm={() => {
            runAction(confirmation.action, confirmation.fields)
            setConfirmation(null)
          }}
        />
      )}
    </div>
  )
}
