import { useState } from 'react'
import {
  CheckInStateSelect,
  checkInPurpose,
  checkInPurposeOptions,
  checkInReturnPage,
  checkInState,
  checkInStates,
  stateForAnswer,
} from '../check-in-status'
import { hasPermission, organizerPermission } from '../permissions'
import { actions } from '../routes'
import { participantStatus } from '../status'

const resetScope = Object.freeze({
  single: 'single',
  fallbackOnly: 'fallback_only',
  all: 'all',
})
const scopes = {
  [resetScope.single]: 'One participant',
  [resetScope.fallbackOnly]: 'Fallback only',
  [resetScope.all]: 'Everyone',
}

function ParticipantSelect({ entries }) {
  return (
    <label>
      Participant
      <select name="giver_id" required defaultValue="">
        <option disabled value="">
          Choose a participant
        </option>
        {entries.map((entry) => (
          <option key={entry.giver_id} value={entry.giver_id}>
            {entry.giver_name} · {entry.giver_id}
          </option>
        ))}
      </select>
    </label>
  )
}

function ManualCheckInForm({ entries, draw, submit }) {
  const [giverId, setGiverId] = useState('')
  const [purpose, setPurpose] = useState(checkInPurpose.dispatch)
  const entry = entries.find((candidate) => candidate.giver_id === giverId)
  const current = entry?.[checkInPurposeOptions[purpose].field] ?? null
  const currentState = stateForAnswer(current)
  return (
    <form
      className="organizer-card content-start"
      onSubmit={(event) => {
        event.preventDefault()
        submit(actions.checkInStatus, new FormData(event.currentTarget))
      }}
    >
      <div className="space-y-0.5">
        <h3>Manual check-in status</h3>
        <p className="text-xs text-(--organizer-muted)">
          Record a participant update received outside the portal.
        </p>
      </div>
      <input type="hidden" name="draw_id" value={draw} />
      <input type="hidden" name="return_to" value={checkInReturnPage.actions} />
      <label>
        Participant for check-in status
        <select
          name="giver_id"
          required
          value={giverId}
          onChange={(event) => setGiverId(event.target.value)}
        >
          <option disabled value="">
            Choose a participant
          </option>
          {entries.map((candidate) => (
            <option key={candidate.giver_id} value={candidate.giver_id}>
              {candidate.giver_name} · {candidate.giver_id}
            </option>
          ))}
        </select>
      </label>
      <label>
        Check-in purpose
        <select name="purpose" value={purpose} onChange={(event) => setPurpose(event.target.value)}>
          {Object.entries(checkInPurposeOptions).map(([value, option]) => (
            <option key={value} value={value}>
              {option.label}
            </option>
          ))}
        </select>
      </label>
      <CheckInStateSelect
        key={`${giverId}:${purpose}`}
        label="New check-in status"
        name="status_value"
        defaultValue={entry ? currentState : checkInState.unanswered}
      />
      <p className="text-xs text-(--organizer-muted)">
        Current: {entry ? checkInStates[currentState] : 'Choose a participant'}
      </p>
      <button className="secondary" disabled={!entry}>
        Save check-in status
      </button>
    </form>
  )
}

export function Actions({ data, submit }) {
  const [scope, setScope] = useState('')
  if (!data.draw_id) return <p role="status">No active draw.</p>
  const pending = data.entries.filter((entry) => entry.status === participantStatus.pending)
  const draw = data.draw_id

  return (
    <div className="grid items-start gap-6 lg:grid-cols-3">
      {hasPermission(data.viewer, organizerPermission.updateCheckInStatus) && (
        <ManualCheckInForm entries={data.entries} draw={draw} submit={submit} />
      )}
      {hasPermission(data.viewer, organizerPermission.confirmDirectReveal) && (
        <form
          className="organizer-card content-start"
          onSubmit={(event) => {
            event.preventDefault()
            submit(actions.manual, new FormData(event.currentTarget))
          }}
        >
          <div className="space-y-0.5">
            <h3>Manual direct reveal</h3>
            <p className="text-xs text-(--organizer-muted)">
              Mark a pending participant after sharing their match outside the app.
            </p>
          </div>
          <input type="hidden" name="draw_id" value={draw} />
          <ParticipantSelect entries={pending} />
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" name="confirmed" value="yes" required />I sent this participant
            their match outside the app.
          </label>
          <button disabled={!pending.length} className="secondary">
            Record manual send
          </button>
        </form>
      )}
      {hasPermission(data.viewer, organizerPermission.resetParticipantStatus) && (
        <form
          className="organizer-card content-start"
          onSubmit={(event) => {
            event.preventDefault()
            submit(actions.reset, new FormData(event.currentTarget))
          }}
        >
          <div className="space-y-0.5">
            <h3>Reset reveal status</h3>
            <p className="text-xs text-(--organizer-muted)">
              Reset reveal badges without changing pairings or PINs.
            </p>
          </div>
          <label>
            Reset scope
            <select
              name="reset_scope"
              required
              value={scope}
              onChange={(event) => setScope(event.target.value)}
            >
              <option disabled value="">
                Select scope
              </option>
              {Object.entries(scopes).map(([key, title]) => (
                <option key={key} value={key}>
                  {title}
                </option>
              ))}
            </select>
          </label>
          {scope === resetScope.single && <ParticipantSelect entries={data.entries} />}
          <button className="secondary">Reset status</button>
        </form>
      )}
    </div>
  )
}
